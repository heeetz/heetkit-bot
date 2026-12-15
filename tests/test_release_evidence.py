"""Mock Actions responses and immutable artifact downloads; never contact GitHub."""

import base64
from copy import deepcopy
import hashlib
from io import BytesIO
import json
import subprocess
import zipfile

import pytest

from scripts import release_evidence as release


SHA = "a" * 40
CONTROLLER = "b" * 40  # Dispatch commit can differ from the selected source commit.
REPO = "test/repo"
VERSION = "1.4.1"
BASE = f"HeetKit-{VERSION}-windows-x64"


@pytest.fixture(autouse=True)
def isolate_actions_summary(monkeypatch):
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)


def archive(files):
    stream = BytesIO()
    with zipfile.ZipFile(stream, "w") as bundle:
        for name, data in files:
            bundle.writestr(name, data)
    return stream.getvalue()


class Actions:
    def __init__(self):
        self.runs = {}
        self.items = {}
        self.payloads = {}
        self.evidence = {}
        self.calls = []
        self.tag_sha = SHA
        self.main_status = "ahead"
        self.mutate_on_recheck = False
        for kind, run_id in (("candidate", 10), ("full", 20)):
            self.runs[run_id] = {
                "id": run_id, "repository": {"full_name": REPO}, "head_repository": {"full_name": REPO},
                "head_branch": "main", "head_sha": CONTROLLER, "run_attempt": 2,
                "path": f".github/workflows/{release.WORKFLOWS[kind]}", "event": "workflow_dispatch",
                "status": "completed", "conclusion": "success",
            }
            self.items[run_id] = []
            self.evidence[kind] = {
                "schema": 1, "kind": kind, "sha": SHA, "repository": REPO, "run_id": run_id,
                "attempt": 2, "workflow_sha": CONTROLLER,
                "workflow_ref": f"{REPO}/.github/workflows/{release.WORKFLOWS[kind]}@refs/heads/main",
            }
        payload = archive([(BASE + suffix, f"original bytes {suffix}") for suffix in release.SUFFIXES])
        artifact = self.add(10, 100, BASE, payload)
        self.evidence["candidate"].update(version=VERSION, artifact_id=100, artifact_digest=artifact["digest"])
        for kind, run_id in (("candidate", 10), ("full", 20)):
            self.add(run_id, run_id + 1, f"{kind}-evidence-2", b"")
            self.refresh(kind)

    def add(self, run_id, artifact_id, name, payload):
        item = {"id": artifact_id, "name": name, "expired": False, "expires_at": "2099-01-01T00:00:00Z",
                "workflow_run": {"id": run_id, "head_sha": CONTROLLER}}
        self.items[run_id].append(item)
        self.set_payload(item, payload)
        return item

    def set_payload(self, item, payload):
        self.payloads[item["id"]] = payload
        item["digest"] = "sha256:" + hashlib.sha256(payload).hexdigest()

    def refresh(self, kind):
        run_id = 10 if kind == "candidate" else 20
        self.set_payload(self.items[run_id][-1], archive([("release-evidence.json", json.dumps(self.evidence[kind]))]))

    def get(self, path):
        self.calls.append(path)
        if path.startswith("commits/"):
            assert path == f"commits/refs%2Ftags%2Fv{VERSION}"
            return {"sha": self.tag_sha}
        if path.startswith("compare/"):
            assert path == f"compare/{SHA}...main"
            return {"status": self.main_status}
        run_id = int(path.rsplit("/", 1)[1])
        data = deepcopy(self.runs[run_id])
        if self.mutate_on_recheck and self.calls.count(path) > 1:
            data["run_attempt"] += 1
        return data

    def artifacts(self, run_id):
        return self.items[run_id]

    def download(self, item, target):
        target.write_bytes(self.payloads[item["id"]])


def verify(tmp_path, api, **overrides):
    options = dict(repository=REPO, sha=SHA, tag=f"v{VERSION}", version=VERSION,
                   candidate_run="10", full_run="20", destination=tmp_path / "outputs", api=api)
    options.update(overrides)
    return release.verify(**options)


def test_exact_selected_sha_and_original_candidate_bytes_are_reused(tmp_path):
    api = Actions()
    verify(tmp_path, api)
    assert {p.name: p.read_bytes() for p in (tmp_path / "outputs").iterdir()} == {
        BASE + suffix: f"original bytes {suffix}".encode() for suffix in release.SUFFIXES
    }


@pytest.mark.parametrize("status", ["diverged", "behind"])
def test_selected_sha_must_be_on_main(tmp_path, status):
    api = Actions()
    api.main_status = status
    with pytest.raises(ValueError, match="not on main"):
        verify(tmp_path, api)


@pytest.mark.parametrize("valid", [True, False])
def test_publication_uses_selected_source_as_data_and_checks_evidence(tmp_path, monkeypatch, valid):
    api = Actions()
    version_file = f'VERSION = "{VERSION}"\nopen("candidate-executed", "w").close()\n'.encode()
    notes = f"# HeetKit v{VERSION}\nSynthetic release notes".encode()
    paths = {"app/version.py": version_file, f"docs/releases/v{VERSION}.md": notes}

    def read_file(sha, path, limit):
        assert sha == SHA
        return paths[path]

    api.source_file = read_file
    monkeypatch.chdir(tmp_path)
    destination = tmp_path / "release-source"
    options = dict(repository=REPO, sha=SHA, tag=f"v{VERSION}", candidate_run="10",
                   full_run="20", destination=destination, api=api)
    if valid:
        assert release.prepare_publication(**options) == (VERSION, False)
        assert (destination / f"docs/releases/v{VERSION}.md").read_bytes() == notes
    else:
        api.runs[10]["conclusion"] = "failure"
        with pytest.raises(ValueError):
            release.prepare_publication(**options)
        assert not destination.exists()
    assert not (tmp_path / "candidate-executed").exists()


@pytest.mark.parametrize("kind,field,value", [
    ("full", "sha", "c" * 40), ("candidate", "sha", "c" * 40),
    ("full", "repository", "other/repo"), ("full", "attempt", 1),
    ("full", "run_id", 99), ("full", "workflow_sha", "c" * 40),
    ("full", "workflow_ref", "test/repo/.github/workflows/other.yml@refs/heads/main"),
    ("full", "schema", 2), ("full", "kind", "other"),
    ("candidate", "version", "1.4.0"), ("candidate", "artifact_id", 99),
    ("candidate", "artifact_digest", "sha256:" + "0" * 64),
])
def test_mismatched_evidence_is_rejected(tmp_path, kind, field, value):
    api = Actions()
    api.evidence[kind][field] = value
    api.refresh(kind)
    with pytest.raises(ValueError):
        verify(tmp_path, api)
    assert not (tmp_path / "outputs").exists()


@pytest.mark.parametrize("run_id,field,value", [
    (10, "conclusion", "failure"), (20, "status", "in_progress"),
    (20, "repository", {"full_name": "other/repo"}),
    (10, "head_repository", {"full_name": "fork/repo"}), (20, "event", "push"),
    (10, "path", ".github/workflows/quick.yml"), (20, "head_branch", "feature"),
])
def test_failed_or_wrong_workflow_cannot_supply_evidence(tmp_path, run_id, field, value):
    api = Actions()
    api.runs[run_id][field] = value
    with pytest.raises(ValueError):
        verify(tmp_path, api)
    assert not (tmp_path / "outputs").exists()


@pytest.mark.parametrize("kind,change,error", [
    ("full", "missing", ValueError), ("candidate", "missing", ValueError),
    ("payload", "missing", ValueError), ("full", "duplicate", ValueError),
    ("payload", {"expired": True}, ValueError),
    ("payload", {"expires_at": "2000-01-01T00:00:00Z"}, ValueError),
    ("payload", {"digest": ""}, ValueError), ("payload", {"digest": None}, TypeError),
    ("payload", {"workflow_run": {"id": 99, "head_sha": CONTROLLER}}, ValueError),
    ("payload", {"workflow_run": {"id": 10, "head_sha": "c" * 40}}, ValueError),
])
def test_unusable_artifacts_fail_closed(tmp_path, kind, change, error):
    api = Actions()
    items = api.items[20 if kind == "full" else 10]
    index = 0 if kind == "payload" else -1
    if change == "missing":
        items.pop(index)
    elif change == "duplicate":
        items.append(deepcopy(items[index]))
    else:
        items[index].update(change)

    with pytest.raises(error):
        verify(tmp_path, api)
    assert not (tmp_path / "outputs").exists()


@pytest.mark.parametrize("options", [{"sha": "main"}, {"sha": "c" * 40}, {"tag": "v1.4.0"},
                                       {"candidate_run": "latest"}, {"full_run": "0"}, {"repository": "../other"}])
def test_explicit_inputs_and_tag_must_match(tmp_path, options):
    with pytest.raises(ValueError):
        verify(tmp_path, Actions(), **options)


@pytest.mark.parametrize("names", [["../private.json"], [BASE + s for s in release.SUFFIXES[:-1]],
                                   [BASE + s for s in release.SUFFIXES] + ["profile.json"]])
def test_only_five_flat_outputs_can_be_extracted(tmp_path, names):
    api = Actions()
    item = api.items[10][0]
    api.set_payload(item, archive([(name, "synthetic") for name in names]))
    api.evidence["candidate"]["artifact_digest"] = item["digest"]
    api.refresh("candidate")
    with pytest.raises(ValueError):
        verify(tmp_path, api)
    assert not (tmp_path / "outputs").exists()


def test_rerunning_a_verified_run_invalidates_readiness(tmp_path):
    api = Actions()
    api.mutate_on_recheck = True
    with pytest.raises(ValueError):
        verify(tmp_path, api)


def test_actual_download_checks_archive_digest(monkeypatch, tmp_path):
    payload = b"synthetic archive bytes"

    def run(args, stdout, check):
        assert args == ["gh", "api", "repos/test/repo/actions/artifacts/123/zip"] and check
        stdout.write(payload)

    monkeypatch.setattr(subprocess, "run", run)
    api = release.GitHub(REPO)
    item = {"id": 123, "digest": "sha256:" + hashlib.sha256(payload).hexdigest()}
    api.download(item, tmp_path / "good.zip")
    item["digest"] = "sha256:" + "0" * 64
    with pytest.raises(ValueError):
        api.download(item, tmp_path / "bad.zip")


def test_artifact_listing_paginates_and_missing_pages_fail(monkeypatch):
    api = release.GitHub(REPO)
    calls = []

    def get(path):
        calls.append(path)
        return {"total_count": 2, "artifacts": [{"id": len(calls)}]}

    monkeypatch.setattr(api, "get", get)
    assert api.artifacts(10) == [{"id": 1}, {"id": 2}]
    assert calls[-1].endswith("page=2")
    monkeypatch.setattr(api, "get", lambda _: {"total_count": 1, "artifacts": []})
    with pytest.raises(ValueError):
        api.artifacts(10)


@pytest.mark.parametrize("kind", ["full", "candidate"])
def test_record_uses_resolved_sha_and_current_run_attempt(monkeypatch, tmp_path, kind):
    env = {"SELECTED_SHA": SHA, "GITHUB_REF": "refs/heads/main", "GITHUB_REPOSITORY": REPO,
           "GITHUB_RUN_ID": "10", "GITHUB_RUN_ATTEMPT": "2", "GITHUB_SHA": CONTROLLER,
           "GITHUB_WORKFLOW_REF": f"{REPO}/.github/workflows/{release.WORKFLOWS[kind]}@refs/heads/main",
           "APP_VERSION": VERSION, "CANDIDATE_ARTIFACT_ID": "100", "CANDIDATE_ARTIFACT_DIGEST": "0" * 64}
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    target = tmp_path / "evidence.json"
    release.record(kind, target)
    data = json.loads(target.read_text())
    assert data["sha"] == SHA and data["workflow_sha"] == CONTROLLER and data["attempt"] == 2
    assert ("artifact_id" in data) is (kind == "candidate")
    monkeypatch.setenv("GITHUB_REF", "refs/tags/v1.4.1")
    with pytest.raises(ValueError):
        release.record(kind, target)


def test_signed_update_sidecars_are_verified_and_written_next_to_the_installer(tmp_path):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

    signer = Ed25519PrivateKey.generate()
    publisher = tmp_path / "publisher.pub"
    publisher.write_text(signer.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex())
    installer = tmp_path / "release-artifacts" / f"{BASE}-setup.exe"
    installer.parent.mkdir()
    installer.write_bytes(b"synthetic installer")
    manifest = json.dumps({"version": VERSION, "asset": installer.name, "size": installer.stat().st_size,
                           "sha256": hashlib.sha256(installer.read_bytes()).hexdigest()}).encode()
    encode = lambda data: base64.b64encode(data).decode()
    release.verify_update_sidecars(tmp_path, VERSION, encode(manifest), encode(signer.sign(manifest)),
                                   publisher_path=publisher)
    assert installer.with_name(installer.name + ".manifest.json").read_bytes() == manifest
    with pytest.raises(ValueError) as error:
        release.verify_update_sidecars(tmp_path, VERSION, encode(manifest), encode(b"\0" * 64),
                                       publisher_path=publisher)
    assert error.value.code == "updates.release_manifest_failed_publisher_verification"
