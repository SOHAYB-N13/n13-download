"""Static regression checks for the Windows packaging, installer and uninstaller.

These tests do not replace a real install/upgrade/uninstall run.  They lock in
the architectural guarantees that a future edit could silently break:

* no developer-specific absolute paths,
* a standard, selectable installation directory,
* per-user install by default with normal UAC for all-users installs,
* no user-data path in the uninstaller's delete list,
* a production PyInstaller spec that excludes development files,
* a release script that does not delete unrelated release assets.
"""

from __future__ import annotations

import ast
import re
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
ISS = (ROOT / "installer" / "N13-Setup.iss").read_text(encoding="utf-8")
SPEC = (ROOT / "build" / "n13.spec").read_text(encoding="utf-8")
BUILD = (ROOT / "build" / "scripts" / "build_release.ps1").read_text(encoding="utf-8")
MSI_BUILD = (ROOT / "build" / "scripts" / "build_msi.ps1").read_text(encoding="utf-8")
WXS_PATH = ROOT / "installer" / "N13-Setup.wxs"
WXS_TEXT = WXS_PATH.read_text(encoding="utf-8")


def _section(name: str, text: str = ISS) -> str:
    match = re.search(
        rf"^\[{re.escape(name)}\](.*?)(?=^\[|\Z)", text, re.MULTILINE | re.DOTALL
    )
    assert match, f"missing [{name}] section"
    return match.group(1)


def _directives(body: str) -> str:
    """Section body without Inno Setup ``;`` comment lines."""
    return "\n".join(
        line for line in body.splitlines()
        if line.strip() and not line.lstrip().startswith(";")
    )


def test_default_install_dir_is_standard_and_selectable():
    assert "DefaultDirName={autopf}\\{#MyAppName}" in _section("Setup")
    assert "DisableDirPage=no" in _section("Setup")
    assert "UsePreviousAppDir=yes" in _section("Setup")


def test_installation_privilege_model_is_per_user_with_uac_override():
    setup = _section("Setup")
    assert "PrivilegesRequired=lowest" in setup
    assert "PrivilegesRequiredOverridesAllowed=dialog" in setup
    # Never bypass elevation or force admin for a per-user application.
    assert "PrivilegesRequired=admin" not in setup
    assert "runasoriginaluser" not in ISS.lower()


def test_no_developer_specific_paths_in_installer():
    # The repository must not encode this developer's drive/user paths.
    for forbidden in (r"C:\\", r"H:\\", r"C:/", r"H:/", "%USERNAME%"):
        assert forbidden.lower() not in ISS.lower(), f"hardcoded path {forbidden!r}"
    assert "SOHAYB-N13" in ISS  # publisher URL only, not a filesystem path


def test_protocol_registration_uses_the_selected_install_directory():
    registry = _directives(_section("Registry"))
    assert "HKCU" in registry
    assert "{app}\\{#MyAppExeName}" in registry
    assert '"%1"' in registry
    assert "dldm_handler" not in registry
    assert "python" not in registry.lower()


def test_uninstaller_never_deletes_user_data():
    uninstall = _directives(_section("UninstallDelete")).lower()
    for user_path in (
        "{localappdata}",
        "{userappdata}",
        "{appdata}",
        "{userprofile}",
        "{userdocs}",
        "{userdownloads}",
        "%localappdata%",
        "\\n13\\data",
    ):
        assert user_path not in uninstall, f"uninstaller targets user data: {user_path}"
    # Only paths under the application directory may be removed.
    for line in _directives(_section("UninstallDelete")).splitlines():
        line = line.strip()
        if line.startswith("Type:"):
            assert 'Name: "{app}' in line, f"unsafe UninstallDelete entry: {line}"


def test_uninstaller_code_does_not_delete_localappdata():
    code = _section("Code").lower()
    assert "deltree" not in code
    assert "remove-item" not in code
    assert "localappdata" in code  # used only in the informational message
    # The message must say data is preserved and name the real path.
    assert "preserved" in code
    assert "expandconstant('{localappdata}\\n13')" in code


def test_installed_apps_metadata_is_complete():
    setup = _section("Setup")
    for key in (
        "AppId={{B4A7C9D2-5E1F-4A3B-9C8D-7E6F5A4B3C2D}",
        "AppName={#MyAppName}",
        "AppVersion={#MyAppVersion}",
        "AppPublisher={#MyAppPublisher}",
        "UninstallDisplayIcon={app}\\{#MyAppExeName}",
        "UninstallDisplayName={#MyAppName}",
        "SetupIconFile=..\\assets\\icon.ico",
    ):
        assert key in setup, f"missing metadata: {key}"


def test_start_menu_and_optional_desktop_shortcuts():
    icons = _section("Icons")
    assert 'Name: "{autoprograms}\\{#MyAppName}"' in icons
    assert 'Name: "{autoprograms}\\Uninstall {#MyAppName}"' in icons
    assert 'Name: "{autodesktop}\\{#MyAppName}"' in icons
    assert "Tasks: desktopicon" in icons
    assert "Flags: unchecked" in _section("Tasks")


def test_pyinstaller_spec_is_a_one_dir_production_bundle():
    assert "COLLECT(" in SPEC
    assert "console=False" in SPEC
    assert "icon=os.path.join(ROOT, \"assets\", \"icon.ico\")" in SPEC
    assert "collect_all(" not in SPEC
    for data in ("ui", "frontend", "extension", "assets", "icon.ico"):
        assert data in SPEC
    for excluded in ("tests", "comtypes.test", "pywinauto.tests", "pywinauto.linux"):
        assert f'"{excluded}"' in SPEC, f"spec must exclude {excluded}"


def test_bundle_excludes_local_extension_tokens_and_includes_theme_icons():
    assert "def _extension_datas():" in SPEC
    assert 'lowered == "token.json"' in SPEC
    assert 'lowered.endswith(".token.json")' in SPEC
    assert "assets/icons/themes" in SPEC
    assert "assets\", \"icon.png" in SPEC
    assert "Bundle contains local extension configuration" in BUILD
    assert "_internal\\assets\\icons\\themes\\n13-crimson.ico" in BUILD


def test_extension_files_map_to_destination_directories_not_named_folders():
    """Regression v1.5.6: filename destinations produced manifest.json/ dirs."""
    tree = ast.parse(SPEC)
    function = next(
        node for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "_extension_datas"
    )
    module = ast.Module(
        body=[ast.Import(names=[ast.alias(name="os")]), function],
        type_ignores=[],
    )
    namespace = {"ROOT": str(ROOT)}
    exec(compile(ast.fix_missing_locations(module), "n13.spec", "exec"), namespace)
    entries = namespace["_extension_datas"]()
    assert entries
    destinations = {Path(src).name: dest for src, dest in entries}
    assert destinations["manifest.json"] == "extension"
    assert destinations["background.js"] == "extension"
    assert destinations["i18n.js"] == "extension/shared"
    for src, destination in entries:
        relative = Path(src).relative_to(ROOT / "extension")
        expected_parent = relative.parent.as_posix()
        expected = "extension" if expected_parent == "." else f"extension/{expected_parent}"
        assert destination == expected, (src, destination, expected)
        assert Path(src).name.lower() != "token.json"
        assert not Path(src).name.lower().endswith(".token.json")
    # PyInstaller copies the file into the destination directory under its
    # basename; it must never be asked to create a directory named after it.
    assert all(not destination.endswith(Path(src).name) for src, destination in entries)


def test_committed_bundle_template_is_a_valid_loadable_extension():
    template = ROOT / "dist" / "N13" / "_internal" / "extension"
    if not template.exists():
        pytest.skip("production bundle has not been built")
    from browser.extension_locator import validate_extension_dir

    assert (template / "manifest.json").is_file(), "manifest.json must be a file, not a directory"
    ok, reason = validate_extension_dir(template)
    assert ok, reason
    assert (template / "shared" / "i18n.js").is_file()


def test_release_build_gate_validates_extension_tree_not_just_existence():
    assert "validate_extension_dir" in BUILD
    assert '$extensionValidator = "from browser.extension_locator import validate_extension_dir' in BUILD
    assert "v(Path(sys.argv[1]))" in BUILD
    assert "Test-Path -LiteralPath $path -PathType Leaf" in BUILD
    assert "Packaged extension template failed validation" in BUILD


def test_build_script_preserves_unrelated_release_assets():
    # It must not delete the whole release directory (which also holds APKs).
    assert 'Remove-BuildPath (Join-Path $Root "release")' not in BUILD
    assert '"N13-Download-Manager-Setup.exe.sha256.txt"' in BUILD
    assert "sha256" in BUILD.lower()
    # It must reject a bundle that exposes raw Python or development folders.
    assert "*.py" in BUILD
    assert "refusing to remove path outside repository root" in BUILD.lower()


def test_msi_is_a_real_per_user_upgradeable_package_with_the_same_payload():
    root = ET.fromstring(WXS_TEXT)
    namespace = {"w": "http://wixtoolset.org/schemas/v4/wxs"}
    package = root.find("w:Package", namespace)
    assert package is not None
    assert package.attrib["Name"] == "N13 Download Manager"
    assert package.attrib["Manufacturer"] == "N13"
    assert package.attrib["Version"] == "$(var.Version)"
    assert package.attrib["Scope"] == "perUser"
    # Same product family identity as the EXE AppId.
    assert package.attrib["UpgradeCode"] == "{B4A7C9D2-5E1F-4A3B-9C8D-7E6F5A4B3C2D}"
    assert root.find(".//w:MajorUpgrade", namespace) is not None
    assert root.find(".//w:Files[@Include='..\\dist\\N13\\**']", namespace) is not None
    assert 'ARPPRODUCTICON' in WXS_TEXT
    assert 'SourceFile="..\\assets\\icon.ico"' in WXS_TEXT
    assert "\\_internal" not in WXS_TEXT  # whole validated one-dir payload


def test_msi_registers_protocol_metadata_and_native_hosts_for_uninstall():
    assert 'Key="Software\\Classes\\dldm"' in WXS_TEXT
    assert 'Value="&quot;[INSTALLFOLDER]N13.exe&quot; &quot;%1&quot;"' in WXS_TEXT
    assert 'URL:N13 Download Manager Protocol' in WXS_TEXT
    assert 'Software\\Google\\Chrome\\NativeMessagingHosts\\com.n13.download_manager' in WXS_TEXT
    assert 'Software\\Microsoft\\Edge\\NativeMessagingHosts\\com.n13.download_manager' in WXS_TEXT
    assert WXS_TEXT.count("ForceDeleteOnUninstall=\"yes\"") >= 4


def test_msi_removes_runtime_generated_extensions_but_not_user_data():
    assert 'xmlns:util="http://wixtoolset.org/schemas/v4/wxs/util"' in WXS_TEXT
    assert 'Id="GENERATED_EXTENSION_DIR"' in WXS_TEXT
    assert 'Name="GeneratedExtensionDir" Type="string"' in WXS_TEXT
    assert 'Value="[INSTALLFOLDER]_internal\\chrome_extension"' in WXS_TEXT
    assert 'Id="LEGACY_GENERATED_EXTENSION_DIR"' in WXS_TEXT
    assert 'Name="LegacyGeneratedExtensionDir" Type="string"' in WXS_TEXT
    assert 'Value="[INSTALLFOLDER]chrome_extension"' in WXS_TEXT
    assert 'Name="GeneratedExtensionDir" Type="raw"' in WXS_TEXT
    assert WXS_TEXT.count('util:RemoveFolderEx On="uninstall"') == 2
    assert '<Directory Id="InternalFolder" Name="_internal" />' in WXS_TEXT
    assert WXS_TEXT.index('Id="RemoveInternalFolder"') < WXS_TEXT.index(
        'Id="RemoveInstallFolder"'
    )
    assert "WixToolset.Util.wixext" in MSI_BUILD
    assert "[LOCALAPPDATA]" not in WXS_TEXT.upper()


def test_msi_source_only_mentions_data_location_for_preservation_not_deletion():
    assert "%LOCALAPPDATA%\\N13" not in WXS_TEXT
    assert "user-data locations" in WXS_TEXT
    assert "Do not" not in WXS_TEXT  # no lost broad recursive removal directive


def test_msi_and_exe_channels_are_mutually_exclusive():
    assert "DownloadManagerInstalled" in WXS_TEXT
    assert 'Value="MSI"' in WXS_TEXT
    assert "INNO_HKCU_INSTALL" in WXS_TEXT and "INNO_HKLM_INSTALL" in WXS_TEXT
    assert "NOT INNO_HKCU_INSTALL AND NOT INNO_HKLM_INSTALL" in WXS_TEXT
    assert "DownloadManagerInstalled" in ISS
    assert "CompareText(InstallChannel, 'MSI') = 0" in ISS
    assert "Result := False" in ISS


def test_release_build_compiles_msi_after_the_validated_exe_and_hashes_it():
    assert "build_msi.ps1" in BUILD
    assert "N13-Download-Manager-Setup.msi" in BUILD
    assert "N13-Download-Manager-Setup.msi.sha256.txt" in BUILD
    assert "SHA256SUMS.txt" in BUILD
    assert "Wix.exe" not in MSI_BUILD  # correct tool executable capitalization
    assert '"wix.exe"' in MSI_BUILD or 'wix.exe' in MSI_BUILD
    assert "N13-Download-Manager-Setup.msi" in MSI_BUILD
    assert "Get-FileHash" in MSI_BUILD
    assert "D0-CF-11-E0-A1-B1-1A-E1" in MSI_BUILD
    assert "-sice ICE38 -sice ICE64 -sice ICE91" in MSI_BUILD
