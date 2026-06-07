# Copyright Advanced Micro Devices, Inc., or its affiliates.
# SPDX-License-Identifier: MIT

from contextlib import contextmanager
from copy import deepcopy

import pytest
import rocisa

from tensilelite.BenchmarkProblems import _generate_single_solution
from tensilelite.BenchmarkStructs import (
    BenchmarkProcess,
    constructForkPermutations,
)
from tensilelite.Common.Architectures import gfxToIsa
from tensilelite.Common.Capabilities import makeIsaInfoMap
from tensilelite.Common.GlobalParameters import (
    assignGlobalParameters,
    globalParameters,
)
from tensilelite.Common.Types import DebugConfig, makeDebugConfig
from tensilelite.Common.ValidParameters import validParameters
from tensilelite.KernelWriterAssembly import KernelWriterAssembly
from tensilelite.SolutionStructs.Naming import getKernelFileBase
from tensilelite.Toolchain.Assembly import makeAssemblyToolchain
from tensilelite.Toolchain.Validators import ToolchainDefaults, validateToolchain
from tensilelite.create_library.run import generateKernelObjectsFromSolutions

pytestmark = pytest.mark.unit


@contextmanager
def _isolated_globals(isa_info_map):
    saved_global = deepcopy(dict(globalParameters))
    saved_valid = deepcopy(dict(validParameters))
    try:
        assignGlobalParameters({}, isa_info_map)
        yield
    finally:
        globalParameters.clear()
        globalParameters.update(saved_global)
        validParameters.clear()
        validParameters.update(saved_valid)


def _ak16_config(*, persistent=False):
    problem_type = {
        "OperationType": "GEMM",
        "DataType": "H",
        "DataTypeA": "B8",
        "DataTypeB": "H",
        "MacDataTypeA": "H",
        "MacDataTypeB": "H",
        "DestDataType": "H",
        "ComputeDataType": "S",
        "HighPrecisionAccumulate": True,
        "TransposeA": False,
        "TransposeB": False,
        "UseBeta": False,
        "Batched": True,
        "TensorALayoutA": 1,
        "UseBias": 1,
        "BiasDataTypeList": ["h"],
    }
    solution_parameters = {
        "ConvertAfterDS": True,
        "MatrixInstruction": [16, 16, 16, 1, 1, 2, 8, 8, 1],
        "WavefrontSize": 32,
        "AssertFree0ElementMultiple": 16,
        "AssertFree1ElementMultiple": 16,
        "AssertSummationElementMultiple": 64,
        "GlobalReadVectorWidthA": 16,
        "GlobalReadVectorWidthB": 8,
        "WaveSeparateGlobalReadB": 1,
        "PrefetchGlobalRead": 2,
        "PrefetchLocalRead": 0,
        "ClusterLocalRead": 0,
        "DepthU": 64,
        "VectorWidthA": 1,
        "VectorWidthB": 1,
        "MIArchVgpr": True,
        "StaggerU": 32,
        "StaggerUStride": 256,
        "WorkGroupMapping": 4,
        "LocalReadVectorWidth": 16,
        "ScheduleGlobalRead": 1,
        "ScheduleLocalWrite": 1,
        "ScheduleIterAlg": 3,
        "ExpandPointerSwap": False,
        "TransposeLDS": 2,
        "LdsBlockSizePerPadA": 128,
        "LdsBlockSizePerPadB": 128,
        "LdsPadA": 16,
        "LdsPadB": 8,
        "1LDSBuffer": 1,
        "SourceSwap": True,
        "GlobalSplitU": 0 if persistent else 1,
        "StoreVectorWidth": -1,
        "StoreRemapVectorWidth": 0,
        "StorePriorityOpt": True,
        "GroupLoadStore": False,
        "NumElementsPerBatchStore": 0,
        "StoreSyncOpt": 0,
    }
    if persistent:
        solution_parameters.update(
            {
                "StreamK": 3,
                "StreamKAtomic": 0,
                "StreamKXCCMapping": 0,
            }
        )
    size_group = {
        "InitialSolutionParameters": None,
        "BenchmarkCommonParameters": [{"KernelLanguage": ["Assembly"]}],
        "ForkParameters": [
            {key: [value]} for key, value in solution_parameters.items()
        ],
        "BenchmarkJoinParameters": None,
        "BenchmarkFinalParameters": [
            {"ProblemSizes": [{"Exact": [512, 512, 1, 512]}]},
            {"BiasTypeArgs": ["h"]},
            {"FactorDimArgs": [0]},
        ],
    }
    return problem_type, size_group


def _emit_ak16(*, persistent=False):
    compiler = validateToolchain("amdclang++")
    bundler = validateToolchain(ToolchainDefaults.OFFLOAD_BUNDLER)
    isa = gfxToIsa("gfx1151")
    isa_info_map = makeIsaInfoMap([isa], compiler)
    assembler = makeAssemblyToolchain(compiler, bundler, "default").assembler

    with _isolated_globals(isa_info_map):
        problem_type, size_group = _ak16_config(persistent=persistent)
        benchmark_process = BenchmarkProcess(problem_type, size_group, False)
        benchmark_step = benchmark_process[0]
        permutations = list(
            constructForkPermutations(
                benchmark_step.forkParams, benchmark_step.paramGroups
            )
        )
        solution = _generate_single_solution(
            permutations[0],
            benchmark_process.problemType,
            benchmark_step.constantParams,
            assembler,
            makeDebugConfig({}),
            isa_info_map,
        )
        assert solution is not None
        kernel = generateKernelObjectsFromSolutions([solution])[0]
        kernel.duplicate = False
        kernel["BaseName"] = getKernelFileBase(False, kernel)

        rocisa_instance = rocisa.rocIsa.getInstance()
        rocisa_instance.init(tuple(kernel["ISA"]), str(compiler))
        rocisa_instance.setKernel(
            tuple(kernel["ISA"]), kernel["WavefrontSize"]
        )
        writer = KernelWriterAssembly(assembler, DebugConfig())
        writer.setRocIsa(
            rocisa_instance.getData(), rocisa_instance.getOutputOptions()
        )
        error, source = writer.getSourceFileString(kernel)

    return writer, kernel, error, source


def test_ak16_b8_half_fits_vgpr_budget_without_unused_cvttemp():
    writer, _, error, source = _emit_ak16(persistent=False)
    state = writer.states

    assert error == 0
    assert state.a.startVgprValuCvtTemp == -1
    assert state.b.startVgprValuCvtTemp == -1
    assert state.totalVgprs == 256
    assert state.startVgprSerial == 223
    assert state.a.startVgprG2L == 224
    assert state.b.startVgprG2L == 240
    assert "vgprCvtTemp" not in source
    assert "sgprB8PermKLo" in source
    assert "sgprB8PermKHi" in source
    assert "v_perm_b32" in source
    assert "ds_store_b128" in source


def test_ak16_b8_half_persistent_registers_non_post_loop_perm_sgprs():
    writer, _, error, _ = _emit_ak16(persistent=True)

    assert error == 0
    for name in ("B8PermKLo", "B8PermKHi", "B8PermByteLo", "B8PermByteHi"):
        assert name in writer.states.nonPostLoopSgpr
