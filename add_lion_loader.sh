#!/usr/bin/env bash
set -euo pipefail

py - <<'PY'
import ast
from pathlib import Path

p = Path("app.py")
src = p.read_text(encoding="utf-8")

helper_name = "render_lion_loader()"
if helper_name not in src:
    helper = '''
def render_lion_loader():
    return """
    <div id="lion-loader" class="lion-loader is-active" aria-hidden="true">
      <div class="lion-loader-card">
        <div class="lion-track">
          <svg class="lion-svg" viewBox="0 0 220 90" width="220" height="90" role="img" aria-label="Loading">
            <line class="lion-ground" x1="10" y1="78" x2="210" y2="78" />
            <g class="lion-body-group">
              <!-- Tail -->
              <path class="lion-tail" d="M56 48 Q30 34 24 18" fill="none" stroke="#c26d1f" stroke-width="4.5" stroke-linecap="round" />
              <circle class="lion-tail-tuft" cx="23" cy="17" r="5" fill="#6b3410" />
              <!-- Back legs -->
              <g class="lion-leg-back-l">
                <path d="M68 54 L54 76" stroke="#b85d19" stroke-width="8" stroke-linecap="round" />
              </g>
              <g class="lion-leg-back-r">
                <path d="M76 54 L88 76" stroke="#d47a2a" stroke-width="8" stroke-linecap="round" />
              </g>
              <!-- Torso -->
              <ellipse cx="96" cy="48" rx="34" ry="17" fill="#d9822b" />
              <!-- Front legs -->
              <g class="lion-leg-front-l">
                <path d="M122 54 L138 76" stroke="#b85d19" stroke-width="8" stroke-linecap="round" />
              </g>
              <g class="lion-leg-front-r">
                <path d="M128 52 L116 76" stroke="#e08d38" stroke-width="8" stroke-linecap="round" />
              </g>
              <!-- Mane & Head -->
              <circle cx="138" cy="42" r="22" fill="#7c3a12" />
              <circle cx="147" cy="40" r="15" fill="#e08d38" />
              <circle cx="141" cy="27" r="5.5" fill="#c26d1f" />
              <circle cx="154" cy="36" r="2.3" fill="#1f1610" />
              <path d="M159 42 Q164 44 159 47" fill="none" stroke="#4a250b" stroke-width="2.2" stroke-linecap="round" />
            </g>
          </svg>
        </div>
        <div class="lion-label">Loading...</div>
      </div>
    </div>
    <style>
      .lion-loader {
        position: fixed;
        inset: 0;
        z-index: 99999;
        display: flex;
        align-items: center;
        justify-content: center;
        background: rgba(10, 37, 64, 0.72);
        backdrop-filter: blur(3px);
        opacity: 0;
        visibility: hidden;
        pointer-events: none;
        transition: opacity 0.18s ease, visibility 0.18s ease;
      }
      .lion-loader.is-active {
        opacity: 1;
        visibility: visible;
        pointer-events: auto;
      }
      .lion-loader-card {
        display: flex;
        flex-direction: column;
        align-items: center;
        gap: 6px;
        padding: 16px 24px;
        border-radius: 14px;
        background: #0f2942;
        border: 1px solid rgba(255, 255, 255, 0.18);
        box-shadow: 0 14px 36px rgba(0, 0, 0, 0.35);
      }
      .lion-ground {
        stroke: rgba(255, 255, 255, 0.35);
        stroke-width: 3;
        stroke-dasharray: 14 10;
        animation: lion-ground-scroll 0.45s linear infinite;
      }
      .lion-body-group {
        transform-origin: 110px 48px;
        animation: lion-gallop 0.42s ease-in-out infinite;
      }
      .lion-leg-front-l, .lion-leg-back-r {
        transform-origin: 122px 54px;
        animation: lion-stride-a 0.42s ease-in-out infinite;
      }
      .lion-leg-front-r, .lion-leg-back-l {
        transform-origin: 76px 54px;
        animation: lion-stride-b 0.42s ease-in-out infinite;
      }
      .lion-tail {
        transform-origin: 56px 48px;
        animation: lion-tail-swish 0.42s ease-in-out infinite;
      }
      .lion-label {
        color: #f4f7fa;
        font-size: 13px;
        letter-spacing: 0.06em;
        font-weight: 600;
      }
      @keyframes lion-gallop {
        0%, 100% { transform: translateY(0px) rotate(-2deg); }
        50% { transform: translateY(-6px) rotate(2deg); }
      }
      @keyframes lion-stride-a {
        0%, 100% { transform: rotate(24deg); }
        50% { transform: rotate(-26deg); }
      }
      @keyframes lion-stride-b {
        0%, 100% { transform: rotate(-26deg); }
        50% { transform: rotate(24deg); }
      }
      @keyframes lion-tail-swish {
        0%, 100% { transform: rotate(-10deg); }
        50% { transform: rotate(14deg); }
      }
      @keyframes lion-ground-scroll {
        from { stroke-dashoffset: 0; }
        to { stroke-dashoffset: -48; }
      }
    </style>
    <script>
      (function () {
        var el = document.getElementById("lion-loader");
        var hideTimer = null;
        function showLion() {
          if (!el) return;
          el.classList.add("is-active");
          clearTimeout(hideTimer);
          hideTimer = setTimeout(hideLion, 12000);
        }
        function hideLion() {
          if (!el) return;
          clearTimeout(hideTimer);
          el.classList.remove("is-active");
        }
        if (document.readyState === "complete") {
          setTimeout(hideLion, 180);
        } else {
          window.addEventListener("load", function () { setTimeout(hideLion, 180); }, { once: true });
        }
        window.addEventListener("pageshow", hideLion);
        window.addEventListener("beforeunload", showLion);
        document.addEventListener("click", function (ev) {
          var a = ev.target && ev.target.closest ? ev.target.closest("a[href]") : null;
          if (!a) return;
          if (a.target === "_blank" || ev.metaKey || ev.ctrlKey || ev.shiftKey || ev.altKey) return;
          var href = a.getAttribute("href") || "";
          if (!href || href.startsWith("#") || href.startsWith("javascript:") || href.startsWith("mailto:")) return;
          try {
            var url = new URL(href, window.location.origin);
            if (url.origin !== window.location.origin) return;
            if (url.pathname === window.location.pathname && url.search === window.location.search && url.hash) return;
          } catch (_) {
            return;
          }
          showLion();
        }, true);
        document.addEventListener("submit", function (ev) {
          var form = ev.target;
          if (form && form.getAttribute("target") === "_blank") return;
          showLion();
        }, true);
      })();
    </script>
    """
'''
    anchor = "def page("
    idx = src.find(anchor)
    if idx == -1:
        raise SystemExit("def page( not found in app.py")
    src = src[:idx] + helper + "\n" + src[idx:]

if "{render_lion_loader()}" not in src:
    body_close = "</body>"
    idx = src.rfind(body_close)
    if idx == -1:
        idx = src.find("</html>")
    if idx == -1:
        raise SystemExit("Could not find </body> or </html> in page() template")
    src = src[:idx] + "{render_lion_loader()}\n" + src[idx:]

ast.parse(src)
p.write_text(src, encoding="utf-8")
print("Injected render_lion_loader() into app.py; AST OK.")
PY

py -m py_compile app.py
git diff -- app.py | grep -E "^\+|^\-|@@" | head -n 40
git add app.py
git commit -m "Add running lion page-loading and navigation overlay"
git push
