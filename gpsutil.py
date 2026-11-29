"""Browser GPS helpers (pure functions, no Streamlit): the JavaScript the phone runs and the interpretation of its answer.

Why a custom script instead of streamlit-js-eval's built-in get_geolocation(): the built-in one calls
navigator.geolocation.getCurrentPosition() WITHOUT options (no high accuracy, no timeout), drops the reading's timestamp
and gives no reliable way to tell "permission denied" from "no signal" from "timed out". This script:
  * asks for a high-accuracy reading (configurable), never accepts a cached one (maximumAge = 0),
  * gives up after a timeout, including when the user never answers the permission prompt (a wall-clock fallback,
    because the browser's own timeout does not start until the prompt is answered),
  * reports how old the reading is, measured with the PHONE'S OWN clock on both sides (so a wrong phone clock cannot
    reject honest students),
  * reports whether the page is a secure context (geolocation needs HTTPS).
The reading is still only a CLAIM made by the browser: the server validates it (db.validate_position) and nothing here is
proof of physical presence.
"""
import json

ERR_UNSUPPORTED, ERR_DENIED, ERR_UNAVAILABLE, ERR_TIMEOUT = 0, 1, 2, 3     # 1-3 are the Geolocation API's own codes

_KEYS = {ERR_DENIED: "gps_perm_denied", ERR_UNAVAILABLE: "gps_unavailable", ERR_TIMEOUT: "gps_timeout",
         ERR_UNSUPPORTED: "gps_unsupported"}


def build_js(timeout_s: int, high_accuracy: bool, nonce: int = 0) -> str:
    """JavaScript expression (evaluated once per distinct string, hence the nonce) returning a Promise of
    {coords:{latitude,longitude,accuracy}, age_s, secure}  or  {error:{code,message}, secure}."""
    timeout_ms = max(1, int(timeout_s)) * 1000
    opts = {"enableHighAccuracy": bool(high_accuracy), "timeout": timeout_ms, "maximumAge": 0}
    return f"""(function(){{ /* motabaa-gps {int(nonce)} */
  return new Promise(function(resolve){{
    var secure = !!window.isSecureContext, done = false;
    function finish(v){{ if(!done){{ done = true; v.secure = secure; resolve(v); }} }}
    if(!navigator.geolocation){{ finish({{error:{{code:{ERR_UNSUPPORTED},message:"unsupported"}}}}); return; }}
    setTimeout(function(){{ finish({{error:{{code:{ERR_TIMEOUT},message:"no answer"}}}}); }}, {timeout_ms + 5000});
    navigator.geolocation.getCurrentPosition(
      function(p){{ finish({{coords:{{latitude:p.coords.latitude, longitude:p.coords.longitude, accuracy:p.coords.accuracy}},
                            age_s:(Date.now() - p.timestamp)/1000}}); }},
      function(e){{ finish({{error:{{code:e.code, message:String(e.message||"")}}}}); }},
      {json.dumps(opts)});
  }});
}})()"""


def error_key(loc) -> str:
    """i18n key explaining a failed reading to the student."""
    if isinstance(loc, dict):
        if loc.get("secure") is False:
            return "gps_insecure"
        err = loc.get("error")
        if isinstance(err, dict):
            try:
                return _KEYS.get(int(err.get("code")), "gps_denied")
            except (TypeError, ValueError):
                pass
    return "gps_denied"


def parse_reading(loc):
    """Interpret what the browser answered. Returns one of
       ("waiting", None)                       nothing yet
       ("ok", (lat, lon, accuracy, age_s))     raw values; NOT validated here - the server validates them
       ("error", i18n_key)                     failed / unusable answer"""
    if loc is None:
        return "waiting", None
    if not isinstance(loc, dict):
        return "error", "gps_denied"
    coords = loc.get("coords")
    if isinstance(coords, dict):
        return "ok", (coords.get("latitude"), coords.get("longitude"), coords.get("accuracy"), loc.get("age_s"))
    if "error" in loc:
        return "error", error_key(loc)
    return "error", "gps_unavailable"
