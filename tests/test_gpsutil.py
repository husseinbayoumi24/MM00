"""Sprint 2: the browser-side GPS request and the interpretation of its answer (pure functions - no browser needed).
NOT covered here (needs real phones): that a given phone/browser actually returns a good reading."""
import json
import re
import shutil
import subprocess

import pytest

import config
import gpsutil as g
import i18n
from conftest import ROOT


def _options(js):
    return json.loads(re.search(r"getCurrentPosition\(.*?\},\s*(\{.*?\})\);", js, re.S).group(1))


def test_request_options_are_explicit_and_never_use_cached_positions():
    o = _options(g.build_js(20, True))
    assert o == {"enableHighAccuracy": True, "timeout": 20000, "maximumAge": 0}
    assert _options(g.build_js(7, False)) == {"enableHighAccuracy": False, "timeout": 7000, "maximumAge": 0}


def test_timeout_is_never_zero_or_negative_and_has_a_wall_clock_fallback():
    assert _options(g.build_js(0, True))["timeout"] == 1000
    assert _options(g.build_js(-5, True))["timeout"] == 1000
    assert "setTimeout" in g.build_js(20, True) and "25000" in g.build_js(20, True)     # answers even if the prompt is ignored


def test_nonce_makes_every_retry_a_different_script():
    assert g.build_js(20, True, 1) != g.build_js(20, True, 2)


def test_script_reports_age_secure_context_and_error_codes():
    js = g.build_js(20, True)
    for needle in ("isSecureContext", "p.timestamp", "age_s", "e.code", "unsupported"):
        assert needle in js


_NODE = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")


def _run_in_node(js, get_current_position):
    """Run the generated script in Node with a fake browser; returns what the Promise resolved to."""
    prog = ("Object.defineProperty(globalThis,'window',{configurable:true,value:{isSecureContext:true}});\n"
            "Object.defineProperty(globalThis,'navigator',{configurable:true,value:{geolocation:{getCurrentPosition:%s}}});\n"
            "Promise.resolve(eval(%s)).then(v=>{console.log(JSON.stringify(v));process.exit(0);});" % (get_current_position, json.dumps(js)))
    r = subprocess.run(["node", "-e", prog], capture_output=True, text=True, timeout=20)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


@_NODE
def test_script_is_valid_javascript_and_works_with_a_fake_geolocation():
    out = _run_in_node(g.build_js(2, True),
                       "(ok,err,opts)=>ok({coords:{latitude:30.1,longitude:31.2,accuracy:12},timestamp:Date.now()-3000})")
    assert out["coords"] == {"latitude": 30.1, "longitude": 31.2, "accuracy": 12} and 2.5 < out["age_s"] < 4.5 and out["secure"] is True


@_NODE
def test_script_passes_the_requested_options_to_the_browser():
    out = _run_in_node(g.build_js(9, True), "(ok,err,opts)=>err({code:3,message:JSON.stringify(opts)})")
    assert json.loads(out["error"]["message"]) == {"enableHighAccuracy": True, "timeout": 9000, "maximumAge": 0}


@_NODE
@pytest.mark.parametrize("code,key", [(1, "gps_perm_denied"), (2, "gps_unavailable"), (3, "gps_timeout")])
def test_script_maps_browser_errors(code, key):
    out = _run_in_node(g.build_js(2, True), "(ok,err,opts)=>err({code:%d,message:'x'})" % code)
    assert g.parse_reading(out) == ("error", key)


@_NODE
def test_script_gives_up_when_the_user_never_answers_the_prompt():
    js = g.build_js(1, True).replace("6000", "300")        # shrink the wall-clock fallback so the test is fast
    assert g.parse_reading(_run_in_node(js, "()=>{}")) == ("error", "gps_timeout")        # the prompt is never answered


@pytest.mark.parametrize("loc,expected", [
    (None, ("waiting", None)),
    ({"coords": {"latitude": 30.0, "longitude": 31.0, "accuracy": 8}, "age_s": 2}, ("ok", (30.0, 31.0, 8, 2))),
    ({"coords": {"latitude": 30.0, "longitude": 31.0}}, ("ok", (30.0, 31.0, None, None))),            # server will reject it
    ({"error": {"code": 1}}, ("error", "gps_perm_denied")), ({"error": {"code": 2}}, ("error", "gps_unavailable")),
    ({"error": {"code": 3}}, ("error", "gps_timeout")), ({"error": {"code": 0}}, ("error", "gps_unsupported")),
    ({"error": {"code": 1}, "secure": False}, ("error", "gps_insecure")),
    ({"error": {"code": "abc"}}, ("error", "gps_denied")), ({"error": {}}, ("error", "gps_denied")), ({"error": "boom"}, ("error", "gps_denied")),
    ({}, ("error", "gps_unavailable")), ({"coords": "nope"}, ("error", "gps_unavailable")),
    ("garbage", ("error", "gps_denied")), ([], ("error", "gps_denied")), (42, ("error", "gps_denied")),
])
def test_parse_reading(loc, expected):
    assert g.parse_reading(loc) == expected


def test_every_gps_message_exists_in_both_languages():
    keys = {"gps_perm_denied", "gps_unavailable", "gps_timeout", "gps_insecure", "gps_unsupported", "gps_denied", "gps_retry_hint",
            "gps_waiting", "gps_missing"}
    for k in keys:
        assert k in i18n.TEXT and all(x.strip() for x in i18n.TEXT[k]), k


def test_policy_values_are_configurable_and_sane():
    assert config.GPS_MAX_AGE_S >= 0 and config.GPS_AGE_TOLERANCE_S >= 0 and config.GPS_TIMEOUT_S >= 1
    assert isinstance(config.GPS_HIGH_ACCURACY, bool)


def test_the_attendance_page_always_passes_the_reading_age_to_the_server():
    """If this were forgotten the freshness check would silently not run (legacy-caller behaviour of mark_present)."""
    src = open(f"{ROOT}/app.py", encoding="utf-8").read()
    assert "location_age_s=age_s" in src
    assert src.count("db.mark_present(") == 1
