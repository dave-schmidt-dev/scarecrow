"""Hermetic, externally observed Mac root fixture gate; never a production app host."""

from __future__ import annotations

import contextlib
import ctypes
import importlib.util
import json
import os
import plistlib
import pwd
import shutil
import signal
import subprocess
import tempfile
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from xml.etree import ElementTree
from xml.parsers.expat import ExpatError


def _load_sibling(name):
    """Bind gate helpers to this checkout, independent of editable packages."""
    spec = importlib.util.spec_from_file_location(
        f"{__name__}_{name}", Path(__file__).with_name(f"{name}.py")
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


launchservices = _load_sibling("launchservices")
evidence = _load_sibling("native_mac_ui_evidence")


SCHEME = "ScarecrowMacUITests"
FIXTURE_ID = "com.zerodelta.scarecrow.mac.root-ui-fixture"
CASES = (
    "testRootHelpFocusRecovery",
    "testRootLegacyRecoverySuccess",
    "testRootCaptureFollowAndParticipants",
    "testRootCaptureRoutingSelectionPendingAppliedFailureAndAllReturn",
)
RUNNER_BUNDLE_ID = "com.zerodelta.scarecrow.mac.project-root-ui-tests.xctrunner"


def parse_retired_run_ids(raw: str | None, *, current_run_id: str) -> list[str]:
    """Validate the bounded list of prior Runner roots eligible for in-run cleanup."""
    if raw is None:
        return []
    if len(raw) > 1024:
        raise ValueError("Runner retirement list is oversized")
    try:
        ids = json.loads(raw)
    except json.JSONDecodeError as error:
        raise ValueError("Runner retirement list must be JSON") from error
    if not isinstance(ids, list) or len(ids) > 8:
        raise ValueError("Runner retirement list must contain at most eight IDs")
    if str(uuid.UUID(current_run_id)).upper() != current_run_id:
        raise ValueError("Current Runner ID is not canonical")
    seen = set()
    for run_id in ids:
        if not isinstance(run_id, str) or str(uuid.UUID(run_id)).upper() != run_id:
            raise ValueError("Runner retirement IDs must be canonical UUIDs")
        if run_id == current_run_id or run_id in seen:
            raise ValueError("Runner retirement IDs must be unique and not current")
        seen.add(run_id)
    return ids


def add_runner_environment(
    target, *, product, staging, run_id, temporary, scratch, retired_run_ids
):
    """Bind exact fixture paths and retirement request into this xctestrun target."""
    environment = target[SCHEME].setdefault("EnvironmentVariables", {})
    environment.update(
        {
            "SCARECROW_UI_FIXTURE_APP": str(product),
            "SCARECROW_UI_DERIVED_DATA": str(staging),
            "SCARECROW_UI_RUN_ID": run_id,
            "SCARECROW_UI_EXPECTED_TMP": str(temporary),
            "SCARECROW_UI_RECEIPT_DIR": str(scratch / "ownership"),
            "SCARECROW_UI_RENDER_DIR": str(scratch / "renders"),
            "SCARECROW_UI_RETIRED_RUN_IDS": json.dumps(
                retired_run_ids, separators=(",", ":")
            ),
        }
    )
    return environment


def fixture_product(root: Path, derived_data: Path) -> Path:
    """Validate the uniquely owned build product before the UI runner may launch it."""
    cache = derived_data.resolve()
    if not cache.is_relative_to(root.resolve()):
        raise SystemExit("UI fixture cache must belong to this worktree")
    product = cache / "Build/Products/Debug/ScarecrowMacUIFixture.app"
    if product.is_symlink() or product.resolve() != product:
        raise SystemExit("UI fixture product must not redirect outside the cache")
    with (product / "Contents/Info.plist").open("rb") as stream:
        info = plistlib.load(stream)
    if info.get("CFBundleIdentifier") != FIXTURE_ID:
        raise SystemExit("UI fixture product identity mismatch; refusing launch")
    return product


def _process_executable(pid: int) -> str | None:
    """Read only the exact recorded fixture PID, never scan application processes."""
    library = ctypes.CDLL("/usr/lib/libproc.dylib")
    library.proc_pidpath.argtypes = (ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32)
    buffer = ctypes.create_string_buffer(4096)
    if library.proc_pidpath(pid, buffer, len(buffer)) <= 0:
        return None
    return os.fsdecode(buffer.value)


def _process_start(pid: int) -> list[int] | None:
    """Kernel creation identity from public proc_bsdinfo, including microseconds."""

    class BSDInfo(ctypes.Structure):
        _fields_ = [
            ("prefix", ctypes.c_uint32 * 12),
            ("comm", ctypes.c_char * 16),
            ("name", ctypes.c_char * 32),
            ("tail", ctypes.c_uint32 * 6),
            ("seconds", ctypes.c_uint64),
            ("microseconds", ctypes.c_uint64),
        ]

    info = BSDInfo()
    library = ctypes.CDLL("/usr/lib/libproc.dylib")
    library.proc_pidinfo.argtypes = (
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_uint64,
        ctypes.c_void_p,
        ctypes.c_int,
    )
    size = ctypes.sizeof(info)
    if library.proc_pidinfo(pid, 3, 0, ctypes.byref(info), size) != size:
        return None
    return [info.seconds, info.microseconds]


def cleanup_owned_fixture(
    record: dict, product: Path, *, case_root: Path | None = None
) -> None:
    """Clean one nonce/PID/URL-bound fixture, refusing foreign paths or processes."""
    nonce = str(uuid.UUID(record["nonce"]))
    directory = Path(record["directory"])
    parent = (
        case_root if case_root is not None else Path(tempfile.gettempdir()).resolve()
    )
    expected = parent / f"scarecrow-mac-{nonce.upper()}"
    if directory.resolve() != expected or directory.is_symlink():
        raise SystemExit("UI fixture cleanup ownership mismatch")
    pid = record.get("pid")
    executable = str(product / "Contents/MacOS/ScarecrowMacUIFixture")
    if isinstance(pid, int) and pid > 1:
        actual = _process_executable(pid)
        if actual is not None and actual != executable:
            raise SystemExit("UI fixture PID no longer names the owned executable")
        if actual == executable:
            if (
                not record.get("process_start")
                or _process_start(pid) != record["process_start"]
            ):
                raise SystemExit(
                    "UI fixture creation identity uncertain; refusing to kill"
                )
            os.kill(pid, signal.SIGTERM)
            deadline = time.monotonic() + 2
            while (
                time.monotonic() < deadline
                and _process_executable(pid) == executable
                and _process_start(pid) == record["process_start"]
            ):
                time.sleep(0.05)
            if (
                _process_executable(pid) == executable
                and _process_start(pid) == record["process_start"]
            ):
                os.kill(pid, signal.SIGKILL)
    if directory.exists():
        # Protected Runner cleanup owns evidence leaves; the host never recurses.
        if any(directory.iterdir()):
            raise SystemExit("UI fixture cleanup has unvalidated remaining content")
        directory.rmdir()


def runner_temp_root(runner: Path) -> Path:
    """Validate the prospective runner temp domain; Xcode alone provisions it."""
    with (runner / "Contents/Info.plist").open("rb") as stream:
        identity = plistlib.load(stream).get("CFBundleIdentifier")
    if identity != "com.zerodelta.scarecrow.mac.project-root-ui-tests.xctrunner":
        raise SystemExit("UI runner bundle identity mismatch")
    temporary = Path.home() / "Library/Containers" / identity / "Data/tmp"
    return temporary


def cleanup_fixture_preferences(nonce: str, *, execute=None) -> str:
    """Delete exactly one validated fixture nonce suite in this unsandboxed helper."""
    canonical = str(uuid.UUID(nonce)).upper()
    if nonce != canonical:
        raise ValueError("Noncanonical preference nonce")
    domain = f"ScarecrowRootUI.{canonical}"
    execute = execute or subprocess.run

    def call(action):
        command = ["/usr/bin/defaults", action, domain]
        if action == "export":
            command.append("-")
        return execute(
            command,
            capture_output=True,
            text=True,
            timeout=10,
            env={**os.environ, "LC_ALL": "C"},
        )

    deleted = call("delete")
    if deleted.returncode != 0 and not (
        deleted.returncode == 1
        and f"Error: Domain '{domain}' not found." in deleted.stderr
    ):
        raise RuntimeError("Exact fixture preference delete failed")
    observed = call("export")
    absent = (
        observed.returncode == 1
        and f"Error: Domain '{domain}' not found." in observed.stderr
    )
    empty = False
    if observed.returncode == 0 and not observed.stderr.strip():
        try:
            tree = ElementTree.fromstring(observed.stdout)
            empty = (
                plistlib.loads(observed.stdout.encode("utf-8")) == {}
                and tree.tag == "plist"
                and len(tree) == 1
                and tree[0].tag == "dict"
                and len(tree[0]) == 0
                and not "".join(tree.itertext()).strip()
            )
        except (
            plistlib.InvalidFileException,
            ExpatError,
            ElementTree.ParseError,
            ValueError,
        ):
            empty = False
    if not (absent or empty):
        raise RuntimeError("Exact fixture preference absence not confirmed")
    return "deleted" if deleted.returncode == 0 else "already_absent"


def collect_run_evidence(
    scratch: Path,
    output: Path,
    *,
    run_id: str,
    temporary: Path,
    product: Path,
    execute=None,
) -> list[str]:
    """Collect exported Runner proof with the gate's exact preference cleanup owner."""
    return evidence.collect_run_evidence(
        scratch,
        output,
        run_id=run_id,
        temporary=temporary,
        product=product,
        execute=execute,
        cases=CASES,
        fixture_id=FIXTURE_ID,
        cleanup_preferences=cleanup_fixture_preferences,
    )


def stage_test_products(cache: Path, staging: Path) -> Path:
    """Copy the exact generated fixture dependencies with relocatable Xcode paths."""
    account_documents = (Path(pwd.getpwuid(os.getuid()).pw_dir) / "Documents").resolve()
    if staging.resolve().is_relative_to(account_documents):
        raise SystemExit("UI staging must be outside the account Documents directory")
    products = cache.resolve() / "Build/Products"
    descriptors = list(products.glob(f"{SCHEME}_macosx*.xctestrun"))
    if len(descriptors) != 1 or descriptors[0].is_symlink():
        raise SystemExit("UI staging requires exactly one owned generated xctestrun")
    contents = descriptors[0].read_bytes()
    if len(contents) > 1024 * 1024 or b"/Documents/" in contents:
        raise SystemExit(
            "UI staging refuses oversized or Documents-bound configuration"
        )
    descriptor = plistlib.loads(contents)
    target = descriptor.get(SCHEME)
    if not isinstance(target, dict) or target.get("BlueprintName") != SCHEME:
        raise SystemExit("Unsupported or foreign generated UI test configuration")
    dependencies = [
        "Debug/ScarecrowMacUIFixture.app",
        "Debug/ScarecrowMacUITests-Runner.app",
        "Debug/ScarecrowMacUITests-Runner.app/Contents/PlugIns/ScarecrowMacUITests.xctest",
        "Debug/ScarecrowShared.framework",
    ]
    expected = ["__TESTROOT__/" + name for name in dependencies]
    if (
        target.get("DependentProductPaths") != expected
        or target.get("TestHostPath") != expected[1]
        or target.get("UITargetAppPath") != expected[0]
        or target.get("TestBundlePath")
        != "__TESTHOST__/Contents/PlugIns/ScarecrowMacUITests.xctest"
        or target.get("IsUITestBundle") is not True
    ):
        raise SystemExit("UI staging refuses foreign or nonrelocatable test products")
    # The nested xctest is already inside the signed runner; copy each root once.
    destination = staging / "Build/Products"
    for name in (dependencies[0], dependencies[1], dependencies[3]):
        source = products / name
        if source.is_symlink() or not source.is_dir() or source.resolve() != source:
            raise SystemExit("UI staging refuses redirected bundle roots")
        for entry in source.rglob("*"):
            if entry.is_symlink() and not entry.resolve().is_relative_to(source):
                raise SystemExit("UI staging refuses an escaping bundle symlink")
        shutil.copytree(source, destination / name, symlinks=True)
    copied = destination / descriptors[0].name
    shutil.copy2(descriptors[0], copied)
    return copied


STAGED_APPS = (
    "Debug/ScarecrowMacUIFixture.app",
    "Debug/ScarecrowMacUITests-Runner.app",
)


@contextlib.contextmanager
def unregistered_on_exit(staging: Path, progress: Callable):
    """Unregister each staged app from LaunchServices before staging is deleted.

    Runs on success, failure and interrupt. A missing or failing lsregister only
    logs a warning, so the caller's directory cleanup always continues. A signal
    that lands mid-unregister cannot skip the remaining apps, which the caller
    deletes next: every app is attempted, then the first interruption is raised.
    """
    try:
        yield staging
    finally:
        interrupted: BaseException | None = None
        for name in STAGED_APPS:
            try:
                bundle = staging / "Build/Products" / name
                if bundle.is_dir() and not bundle.is_symlink():
                    progress(f"unregistering staged {bundle.name} from LaunchServices")
                    launchservices.unregister(bundle)
            except BaseException as error:
                if interrupted is None:
                    interrupted = error
        if interrupted is not None:
            raise interrupted


def run_mac_ui_tests(
    root: Path, *, run: Callable, progress: Callable, xcode_timeout: float
) -> None:
    """Run registered UI journeys under the caller's canonical UI lock."""
    cache = root / ".build/native-ui-derived-data"
    run_id = str(uuid.uuid4()).upper()
    retired_run_ids = parse_retired_run_ids(
        os.environ.get("SCARECROW_UI_RETIRED_RUN_IDS"), current_run_id=run_id
    )
    output = root / ".logs/native-root-ui" / run_id
    output.mkdir(parents=True)
    project = root / "native/ScarecrowMVP.xcodeproj"
    common = [
        "-project",
        str(project),
        "-scheme",
        SCHEME,
        "-destination",
        "platform=macOS",
        "-configuration",
        "Debug",
        "CODE_SIGNING_ALLOWED=YES",
        "CODE_SIGNING_REQUIRED=YES",
        "CODE_SIGN_IDENTITY=Apple Development",
        "DEVELOPMENT_TEAM=4CJ49V6QHW",
        "CODE_SIGN_STYLE=Automatic",
    ]
    progress("compiling hermetic Mac root UI fixture (no app launch)")
    run(
        ["xcodebuild", "build-for-testing", "-derivedDataPath", str(cache), *common],
        timeout=xcode_timeout,
    )
    product = fixture_product(root, cache)
    runner = product.parent / "ScarecrowMacUITests-Runner.app"
    if runner.is_symlink() or runner.resolve() != runner:
        raise SystemExit("UI runner must not redirect outside the owned cache")
    progress("verifying signed products before temporary staging")
    for bundle in (product, runner, product.parent / "ScarecrowShared.framework"):
        run(["codesign", "--verify", "--strict", str(bundle)], timeout=xcode_timeout)
    with (
        tempfile.TemporaryDirectory(prefix="scarecrow-ui-products-") as staged,
        unregistered_on_exit(Path(staged).resolve(), progress) as staging,
    ):
        descriptor = stage_test_products(cache, staging)
        product = fixture_product(staging, staging)
        runner = product.parent / "ScarecrowMacUITests-Runner.app"
        progress("verifying copied signatures; runner products are outside Documents")
        for bundle in (product, runner, product.parent / "ScarecrowShared.framework"):
            run(
                ["codesign", "--verify", "--strict", str(bundle)], timeout=xcode_timeout
            )
        temporary = runner_temp_root(runner)
        scratch = temporary / f"scarecrow-mac-ui-{run_id}"
        target = plistlib.loads(descriptor.read_bytes())
        add_runner_environment(
            target,
            product=product,
            staging=staging,
            run_id=run_id,
            temporary=temporary,
            scratch=scratch,
            retired_run_ids=retired_run_ids,
        )
        descriptor.write_bytes(plistlib.dumps(target))
        command = [
            "xcodebuild",
            "test-without-building",
            "-xctestrun",
            str(descriptor),
            "-derivedDataPath",
            str(cache),
            "-destination",
            "platform=macOS",
            "-parallel-testing-enabled",
            "NO",
            "-resultBundlePath",
            str(output / "root.xcresult"),
        ]
        command.extend(
            f"-only-testing:{SCHEME}/ScarecrowMacRootFlowUITests/{case}"
            for case in CASES
        )
        progress(
            f"launching only temporarily staged fixture; retained evidence: {output}"
        )
        primary_error = None
        try:
            run(command, timeout=xcode_timeout)
            progress(
                f"{len(CASES)} root XCUI journeys passed; "
                "exact nonce preference cleanup required"
            )
        except BaseException as error:
            primary_error = error
            raise
        finally:
            try:
                errors = collect_run_evidence(
                    scratch, output, run_id=run_id, temporary=temporary, product=product
                )
            except (Exception, SystemExit) as error:
                errors = [str(error)]
            (output / "cleanup.json").write_text(
                json.dumps(
                    {
                        "errors": errors,
                        "preferences": (
                            "See exact reconstructed nonce ledger and cleanup statuses"
                        ),
                    },
                    indent=2,
                )
            )
            if errors:
                progress("UI scratch retention/cleanup errors: " + "; ".join(errors))
                if primary_error is None:
                    raise SystemExit(
                        "UI fixture owned cleanup failed: " + "; ".join(errors)
                    )
