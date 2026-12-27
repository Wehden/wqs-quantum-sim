"""Offline tests for the scqubits CPU/GPU discovery harness."""
import importlib.util
import json
from pathlib import Path
from unittest.mock import Mock

import numpy as np
import pytest

spec = importlib.util.spec_from_file_location('scqubits_probe', Path(__file__).with_name('probe.py'))
probe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)


def test_cases_include_8k_tier_dimensions():
    fixtures = json.loads(probe.FIXTURES.read_text())
    screen = fixtures['screen']
    assert screen[14] == ['Fluxonium', 8192, 32, 'vectors']
    assert screen[15] == ['FluxQubit', 45, 32, 'vectors']
    assert probe.case_dimension(*screen[14][:2]) == 8192
    assert probe.case_dimension(*screen[15][:2]) == 8281


def test_memory_estimate_bounds_for_8k_tier():
    for dimension in (8192, 8281):
        estimate = probe.memory_estimate_bytes(dimension)
        assert estimate > 16 * probe.GIB * 0.75
        assert estimate <= 64 * probe.GIB * 0.75
        assert estimate <= 117 * probe.GIB * 0.75


def test_plan_arms_dense_only_and_skip_cpu1():
    assert probe.plan_arms('FluxQubit', gpu=True, dense_only=False, skip_cpu1=False) == [
        ('cpu-dense', 1), ('cpu-dense', 8), ('cpu-sparse', 8), ('gpu-dense', 1), ('gpu-sparse', 1),
    ]
    assert probe.plan_arms('FluxQubit', gpu=True, dense_only=True, skip_cpu1=True) == [
        ('cpu-dense', 8), ('gpu-dense', 1),
    ]
    assert probe.plan_arms('Fluxonium', gpu=True, dense_only=True, skip_cpu1=True) == [
        ('cpu-dense', 8), ('gpu-dense', 1),
    ]


def test_select_reference_falls_back_to_cpu_dense_8():
    ref1 = {'energies': np.array([0.0, 1.0])}
    ref8 = {'energies': np.array([0.0, 1.0 + 1e-12])}
    assert probe.select_reference({('cpu-dense', 1): ref1, ('cpu-dense', 8): ref8})[0] == ('cpu-dense', 1)
    assert probe.select_reference({('cpu-dense', 8): ref8, ('gpu-dense', 1): ref8})[0] == ('cpu-dense', 8)
    assert probe.select_reference({('gpu-dense', 1): ref8}) == (None, None)


def test_verify_accepts_phase_rotated_eigenvectors_and_rejects_energy_drift():
    energies = np.array([0.0, 1.5, 1.5 + 1e-11, 3.2])
    rng = np.random.default_rng(7)
    q, _ = np.linalg.qr(rng.standard_normal((8, 4)) + 1j * rng.standard_normal((8, 4)))
    ref = {'energies': energies, 'vectors': q}
    rot = np.eye(4, dtype=np.complex128)
    theta = 0.4
    rot[1:3, 1:3] = [[np.cos(theta), -np.sin(theta)], [np.sin(theta), np.cos(theta)]]
    rot[0, 0] = np.exp(1j * 0.7)
    probe.verify(ref, {'energies': energies + 1e-11, 'vectors': q @ rot})
    with pytest.raises(AssertionError):
        probe.verify(ref, {'energies': energies + 1e-6, 'vectors': q @ rot})


def test_parse_args_accepts_large_tier_flags_and_rejects_invalid_bounds():
    args = probe.parse_args([
        '--cases', '14,15', '--trials', '5', '--gpu', '--dense-only', '--skip-cpu1',
        '--as-gib', '0', '--ram-gib', '117', '--vram-gib', '80', '--timeout', '300',
    ])
    assert (args.as_gib, args.ram_gib, args.vram_gib, args.timeout) == (0, 117, 80, 300)
    assert args.dense_only and args.skip_cpu1 and args.gpu
    for bad in (['--as-gib', '-1'], ['--ram-gib', '0'], ['--vram-gib', '0'], ['--timeout', '601'], ['--trials', '0']):
        with pytest.raises(SystemExit):
            probe.parse_args(bad)


def test_as_gib_zero_skips_rlimit_as_on_child(tmp_path, monkeypatch, capsys):
    configure = Mock()
    monkeypatch.setattr(probe.resource, 'setrlimit', configure)
    monkeypatch.setattr(probe.resource, 'getrlimit', Mock(return_value=(probe.resource.RLIM_INFINITY,) * 2))
    output = tmp_path / 'out.npz'
    args = probe.parse_args([
        '--child', '0', '--output', str(output), '--arm', 'cpu-dense', '--threads', '1',
        '--as-gib', '0', '--ram-gib', '16', '--vram-gib', '16',
    ])
    probe.child(args)
    assert configure.call_args_list == [
        ((probe.resource.RLIMIT_FSIZE, (12 * 1024**2,) * 2),),
    ]
    record = json.loads(capsys.readouterr().out)
    assert record['status'] == 'ok'
    assert record['address_limit_bytes'] is None
    assert record['dimension'] == 61


def test_run_smoke_cpu_fallback_to_8_threads(capsys):
    args = probe.parse_args([
        '--cases', '0', '--trials', '1', '--dense-only', '--skip-cpu1',
        '--as-gib', '0', '--ram-gib', '16', '--timeout', '60',
    ])
    assert probe.run(args) == 0
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.strip()]
    attempts = [row for row in lines if 'arm' in row]
    assert any(row['arm'] == 'cpu-dense' and row['threads'] == 8 and row['correctness'] == 'pass'
               and row['reference_arm'] == 'cpu-dense:8' for row in attempts)
    assert not any(row['arm'] == 'cpu-dense' and row['threads'] == 1 for row in attempts)
