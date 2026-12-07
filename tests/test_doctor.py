import json

from app import doctor
from app.doctor import FAIL, WARN, inspect_profile


def write_profile(root, *, ext_path=None, dev_mode=False, signed_in=False, disabled=False):
    default = root / "Default"
    default.mkdir(parents=True)
    settings = {}
    if ext_path:
        settings["abc"] = {"location": 4, "path": str(ext_path), "disable_reasons": [1] if disabled else []}
    (default / "Secure Preferences").write_text(json.dumps({"extensions": {"settings": settings}}))
    prefs = {"extensions": {"ui": {"developer_mode": dev_mode}}}
    if signed_in:
        prefs["account_info"] = [{"email": "x"}]
    (default / "Preferences").write_text(json.dumps(prefs))


def titles(findings, level):
    return " | ".join(f.title for f in findings if f.level == level)


def test_removed_extension_is_the_reported_cause(tmp_path, config, db, clock):
    write_profile(tmp_path / "p", signed_in=True)
    info = inspect_profile(tmp_path / "p", tmp_path / "ext")
    assert info.extension_installed is False and info.signed_in and info.developer_mode is False
    db.set_state("extension_last_seen", clock() - 3600)
    findings = doctor.diagnose(config, db, clock(), profile=info, running=True)
    assert findings[0].level == FAIL
    assert "제거됨" in titles(findings, FAIL) and "작업을 가져가지 않음" in titles(findings, FAIL)
    assert "개발자 모드" in titles(findings, WARN) and "Google 계정" in titles(findings, WARN)
    assert doctor.report(findings).startswith("🩺 진단: 조치가 필요합니다")


def test_installed_and_disabled_detection(tmp_path):
    ext = tmp_path / "ext"
    ext.mkdir()
    write_profile(tmp_path / "a", ext_path=ext, dev_mode=True)
    assert inspect_profile(tmp_path / "a", ext).extension_installed is True
    write_profile(tmp_path / "b", ext_path=ext, disabled=True)
    assert inspect_profile(tmp_path / "b", ext).extension_disabled is True
    assert inspect_profile(tmp_path / "missing", ext).exists is False


def test_healthy_state_reports_ok(config, db, clock):
    db.set_state("extension_last_seen", clock() - 10)
    findings = doctor.diagnose(config, db, clock(), check_local=False)
    assert doctor.report(findings).startswith("🩺 진단: 이상 없음")


def test_developer_mode_in_secure_preferences(tmp_path):
    write_profile(tmp_path / "p", dev_mode=False)
    secure = tmp_path / "p" / "Default" / "Secure Preferences"
    data = json.loads(secure.read_text())
    data["extensions"]["ui"] = {"developer_mode": True}
    secure.write_text(json.dumps(data))
    assert inspect_profile(tmp_path / "p", tmp_path / "ext").developer_mode is True
