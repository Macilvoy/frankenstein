from __future__ import annotations

from pathlib import Path

import pytest

from integrations.windows_acl import (
    WindowsAclError,
    WindowsAclRollbackError,
    WindowsAclVerificationError,
    WindowsDirectoryAclBackend,
    compile_protected_directory_dacl,
    protected_dacl_sddl_matches,
)
from integrations.windows_service_provisioning import ProvisioningAclPolicy


class FakeAclAdapter:
    def __init__(self, path: Path):
        self.path = path
        self.directory = True
        self.reparse = False
        self.current = "D:P(A;;FA;;;SY)"
        self.writes: list[str] = []
        self.mismatch_next_read = False
        self.fail_restore = False

    def resolve_sid(self, principal: str) -> str:
        return {
            "SYSTEM": "S-1-5-18",
            "BUILTIN\\Administrators": "S-1-5-32-544",
            r"NT SERVICE\FrankensteinWorker": "S-1-5-80-12345",
        }[principal]

    def is_directory(self, path: Path) -> bool:
        return self.directory

    def is_reparse_point(self, path: Path) -> bool:
        return self.reparse

    def read_dacl_sddl(self, path: Path) -> str:
        if self.mismatch_next_read:
            self.mismatch_next_read = False
            return "D:P(A;;FA;;;S-1-5-18)"
        return self.current

    def write_dacl_sddl(self, path: Path, sddl: str) -> None:
        self.writes.append(sddl)
        if self.fail_restore and sddl == "D:P(A;;FA;;;SY)":
            raise OSError("simulated restore failure")
        self.current = sddl
        if sddl != "D:P(A;;FA;;;SY)":
            self.mismatch_next_read = getattr(self, "inject_mismatch", False)


def policy(path: Path, rights: str = "full-control") -> ProvisioningAclPolicy:
    return ProvisioningAclPolicy(
        path=path,
        principals=("SYSTEM", "BUILTIN\\Administrators", r"NT SERVICE\FrankensteinWorker"),
        service_rights=rights,
    )


def test_compile_protected_directory_dacl_uses_exact_allow_list(tmp_path):
    target = tmp_path / "private"
    adapter = FakeAclAdapter(target)

    compiled = compile_protected_directory_dacl(policy(target), adapter)

    assert compiled.path == target
    assert compiled.sddl == (
        "D:P"
        "(A;OICI;FA;;;S-1-5-18)"
        "(A;OICI;FA;;;S-1-5-32-544)"
        "(A;OICI;FA;;;S-1-5-80-12345)"
    )


def test_compile_binary_policy_uses_read_and_execute_only(tmp_path):
    adapter = FakeAclAdapter(tmp_path / "bin")
    compiled = compile_protected_directory_dacl(policy(adapter.path, "read-execute"), adapter)
    assert "(A;OICI;GRGX;;;S-1-5-80-12345)" in compiled.sddl
    assert "FA" not in compiled.sddl


def test_apply_requires_transaction_owned_directory(tmp_path):
    adapter = FakeAclAdapter(tmp_path / "private")
    with pytest.raises(WindowsAclError, match="created by this transaction"):
        WindowsDirectoryAclBackend(adapter).apply(policy(adapter.path), created_by_transaction=False)
    assert adapter.writes == []


@pytest.mark.parametrize("directory,reparse", [(False, False), (True, True)])
def test_apply_rejects_non_directory_or_reparse_target(tmp_path, directory, reparse):
    adapter = FakeAclAdapter(tmp_path / "private")
    adapter.directory = directory
    adapter.reparse = reparse
    with pytest.raises(WindowsAclError):
        WindowsDirectoryAclBackend(adapter).apply(policy(adapter.path), created_by_transaction=True)
    assert adapter.writes == []


def test_apply_writes_and_reads_back_exact_dacl(tmp_path):
    adapter = FakeAclAdapter(tmp_path / "private")

    result = WindowsDirectoryAclBackend(adapter).apply(
        policy(adapter.path), created_by_transaction=True
    )

    assert adapter.current == result.sddl
    assert adapter.writes == [result.sddl]


def test_apply_restores_previous_dacl_when_readback_mismatches(tmp_path):
    adapter = FakeAclAdapter(tmp_path / "private")
    adapter.inject_mismatch = True

    with pytest.raises(WindowsAclVerificationError):
        WindowsDirectoryAclBackend(adapter).apply(
            policy(adapter.path), created_by_transaction=True
        )

    assert adapter.current == "D:P(A;;FA;;;SY)"
    assert adapter.writes[-1] == "D:P(A;;FA;;;SY)"


def test_apply_fails_closed_when_previous_dacl_cannot_be_restored(tmp_path):
    adapter = FakeAclAdapter(tmp_path / "private")
    adapter.inject_mismatch = True
    adapter.fail_restore = True

    with pytest.raises(WindowsAclRollbackError, match="restoration is unverified"):
        WindowsDirectoryAclBackend(adapter).apply(
            policy(adapter.path), created_by_transaction=True
        )


def test_compiler_rejects_unknown_rights_and_unprotected_policy(tmp_path):
    adapter = FakeAclAdapter(tmp_path / "private")
    with pytest.raises(ValueError, match="Unsupported"):
        compile_protected_directory_dacl(policy(adapter.path, "modify"), adapter)
    unprotected = ProvisioningAclPolicy(
        adapter.path, ("SYSTEM",), "full-control", inheritance="inherited"
    )
    with pytest.raises(ValueError, match="protected"):
        compile_protected_directory_dacl(unprotected, adapter)


def test_compiler_rejects_invalid_resolved_sid(tmp_path):
    adapter = FakeAclAdapter(tmp_path / "private")
    adapter.resolve_sid = lambda principal: "not-a-sid"
    with pytest.raises(WindowsAclError, match="valid SID"):
        compile_protected_directory_dacl(policy(adapter.path), adapter)



def test_semantic_dacl_match_accepts_windows_sid_aliases_and_auto_inherited_marker():
    expected = (
        "D:P"
        "(A;OICI;FA;;;S-1-5-18)"
        "(A;OICI;FA;;;S-1-5-32-544)"
        "(A;OICI;FA;;;S-1-5-4)"
    )
    actual = "D:PAI(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;FA;;;IU)"

    assert protected_dacl_sddl_matches(actual, expected)


@pytest.mark.parametrize(
    ("actual", "expected"),
    [
        ("D:(A;OICI;FA;;;SY)", "D:P(A;OICI;FA;;;S-1-5-18)"),
        ("D:PAI(A;OICI;FA;;;SY)(A;OICI;FA;;;WD)", "D:P(A;OICI;FA;;;S-1-5-18)"),
        ("D:PAI(A;OICI;GRGX;;;SY)", "D:P(A;OICI;FA;;;S-1-5-18)"),
        ("D:PAI(A;CI;FA;;;SY)", "D:P(A;OICI;FA;;;S-1-5-18)"),
        ("D:PAI(A;OICI;FA;;;BA)", "D:P(A;OICI;FA;;;S-1-5-18)"),
        ("D:PA(A;OICI;FA;;;SY)", "D:P(A;OICI;FA;;;S-1-5-18)"),
    ],
)
def test_semantic_dacl_match_rejects_unprotected_or_changed_allow_list(actual, expected):
    assert not protected_dacl_sddl_matches(actual, expected)
