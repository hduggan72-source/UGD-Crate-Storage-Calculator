from flask import Flask, render_template, request, send_file, jsonify, abort
import io
import json
from reportlab.lib.pagesizes import letter
from reportlab.pdfgen import canvas
from reportlab.lib.utils import ImageReader
from reportlab.lib import colors
import datetime
import math
import os
import base64
import textwrap
from io import BytesIO
import requests
from pypdf import PdfWriter, PdfReader as PyPdfReader
import ezdxf
from ezdxf.addons import Importer

app = Flask(__name__)

# Flask/Werkzeug rejects non-file form data over 500,000 bytes by default
# (413 "Request Entity Too Large"). The Report PDF posts the schematic canvas
# as a base64 form field, which can exceed that in browsers without WebP
# encoding. Raised to 5 MB as a server-side safety net behind the client-side
# downscale in index.html.
app.config['MAX_FORM_MEMORY_SIZE'] = 5 * 1024 * 1024

# ══════════════════════════════════════════════════════════════════
#  PDF FONTS — Wavin brand fonts (global team direction, Nov 2026)
#  Body = Nunito, headers = Lora Bold. Both are SIL OFL fonts bundled in
#  static/fonts/ (licence texts alongside). If any file is missing or fails
#  to register, every PDF falls back to built-in Helvetica so exports never
#  break because of a font problem.
# ══════════════════════════════════════════════════════════════════
_F_REG, _F_BOLD, _F_OBL, _F_HEAD = 'Helvetica', 'Helvetica-Bold', 'Helvetica-Oblique', 'Helvetica-Bold'
try:
    from reportlab.pdfbase import pdfmetrics as _pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont as _TTFont
    _FONT_DIR = os.path.join(app.static_folder, 'fonts')
    for _name, _file in (('Nunito', 'Nunito-Regular.ttf'), ('Nunito-Bold', 'Nunito-Bold.ttf'),
                         ('Nunito-Italic', 'Nunito-Italic.ttf'), ('Nunito-BoldItalic', 'Nunito-BoldItalic.ttf'),
                         ('Lora-Bold', 'Lora-Bold.ttf')):
        _pdfmetrics.registerFont(_TTFont(_name, os.path.join(_FONT_DIR, _file)))
    _pdfmetrics.registerFontFamily('Nunito', normal='Nunito', bold='Nunito-Bold',
                                   italic='Nunito-Italic', boldItalic='Nunito-BoldItalic')
    _F_REG, _F_BOLD, _F_OBL, _F_HEAD = 'Nunito', 'Nunito-Bold', 'Nunito-Italic', 'Lora-Bold'
except Exception as _font_err:  # pragma: no cover - fallback path
    print(f'[PDF fonts] Nunito/Lora unavailable, using Helvetica: {_font_err}')

# ══════════════════════════════════════════════════════════════════
#  CLIENT-FACING BETA CONFIG
#  PRICING_ENABLED : set to "False" in Render env to strip all cost/quote
#                     UI, JS, and routes for the client-facing BETA build.
#  BETA_ENABLED    : manual kill switch — set to "False" in Render env to
#                     take the BETA offline. No auto-expiry.
# ══════════════════════════════════════════════════════════════════
PRICING_ENABLED = os.environ.get("PRICING_ENABLED", "True").strip().lower() != "false"
BETA_ENABLED    = os.environ.get("BETA_ENABLED", "True").strip().lower() != "false"

# ── Cumulative stack height (ft) per layer count — SINGLE SOURCE OF TRUTH ─────
# Every calculator route, PDF/DXF export and CONFIG_DATA reads these two lists.
# SC-9 / SC-10 are INTERNAL pricing/design-tool options only (not on standard
# Wavin documentation, which stops at SC-8). Their heights extend the SC-8
# value by a 1.3125 ft per-layer step, as specified by James — they are NOT
# from AQ-200-01. EX is deliberately limited to 8 layers.
# Step = 1.3125 ft/layer: SC-9 = 10.581 + 1.3125 = 11.8935 -> 11.894 (round half up,
# written as a literal because Python's round() gives 11.893 on that float);
# SC-10 = 10.581 + 2 x 1.3125 = 13.206. JS tables in index.html mirror these.
SC_LAYER_HEIGHTS = [1.394, 2.707, 4.019, 5.331, 6.644, 7.956, 9.268, 10.581,
                    11.894,    # SC-9
                    13.206]    # SC-10
EX_LAYER_HEIGHTS = [1.509, 3.018, 4.528, 6.037, 7.546, 9.055, 10.564, 12.073]


@app.before_request
def _check_beta_enabled():
    if BETA_ENABLED or request.path.startswith('/static'):
        return None
    return render_template('beta_unavailable.html'), 503


@app.before_request
def _check_multi_tank_beta_scope():
    # Multi-tank is explicitly out of scope for the client-facing BETA (single-
    # tank only) — PRICING_ENABLED=False is the same flag that marks this
    # deployment as the BETA build. Block every /multi* route (page, calculate,
    # and all downloads) rather than just stripping pricing from multi_tank.html,
    # since that template is otherwise untouched.
    if not PRICING_ENABLED and request.path.startswith('/multi'):
        abort(404)


# SC-9 / SC-10 are INTERNAL options (standard Wavin documentation stops at SC-8).
# The client-facing BETA (PRICING_ENABLED=False) must never offer or accept them:
# the single-tank dropdown stops at 8 (index.html) and this check rejects any
# hand-posted layer count above 8 on every route, form or JSON.
_BETA_MAX_LAYERS = 8

def _layer_values_in_request():
    vals = [request.form.get('layers'), request.args.get('layers')]
    # force=True: the JSON handlers parse with force=True (any Content-Type), so
    # the guard must too, or a text/plain body would slip past the cap.
    j = request.get_json(force=True, silent=True)
    if isinstance(j, dict):
        vals.append(j.get('layers'))
        inp = j.get('inputs')
        containers = [inp] if isinstance(inp, dict) else []
        for holder in [j] + containers:
            tanks = holder.get('tanks')
            if isinstance(tanks, list):
                containers.extend(t for t in tanks if isinstance(t, dict))
        for cdict in containers:
            vals.append(cdict.get('layers'))
    return vals

@app.before_request
def _check_beta_layer_cap():
    if PRICING_ENABLED or request.method != 'POST':
        return None
    for v in _layer_values_in_request():
        try:
            if v not in (None, '') and int(float(v)) > _BETA_MAX_LAYERS:
                return f'Layer count above {_BETA_MAX_LAYERS} is not available in this build.', 400
        except (TypeError, ValueError):
            continue
    return None


# ── Module-level crate dimensions (used by all calc functions) ──
MODULE_WID = 1.9685   # ft
MODULE_LEN = 3.937    # ft

# ── PT-ROW™ stacked / multi-row layout (AQ-100-25) ───────────────
# Wrap extension by PT-ROW stack height (note 1.2: 18" / 36" / 48").
PTROW_WRAP_EXT_FT = {1: 1.5, 2: 3.0, 3: 4.0}


def ptrow_stack_layers(requested, tank_layers):
    """PT-ROW stack height: 1-3 layers, never taller than the tank."""
    try:
        n = int(float(requested))
    except (TypeError, ValueError, OverflowError):
        n = 1
    return max(1, min(n, 3, int(tank_layers)))


def ptrow_row_count(requested):
    """Number of side-by-side PT-ROW rows (minimum 1)."""
    try:
        n = int(float(requested))
    except (TypeError, ValueError, OverflowError):
        n = 1
    return max(1, n)


def ptrow_layout(positions_required, stack, rows, layer_heights, waste_pct):
    """
    Layout and woven fabric for a PT-ROW.
    A "position" is one crate footprint; it holds `stack` crates.
    Adjacent rows share one wrap (bottom spans all rows, two outer sides only).
    """
    height = layer_heights[stack - 1]
    wrap = PTROW_WRAP_EXT_FT[stack]
    out = {'positions': 0, 'per_row': 0, 'crates': 0, 'height': height, 'wrap': wrap,
           'fab_w': 0.0, 'fab_l': 0.0, 'raw_ft2': 0.0, 'ft2': 0.0, 'yd2': 0}
    if positions_required <= 0:
        return out
    per_row = math.ceil(positions_required / rows)
    out['per_row'] = per_row
    out['positions'] = per_row * rows
    out['crates'] = per_row * rows * stack
    out['fab_w'] = rows * MODULE_WID + 2 * height + 2 * wrap
    out['fab_l'] = per_row * MODULE_LEN + 2 * wrap
    out['raw_ft2'] = out['fab_w'] * out['fab_l']
    out['ft2'] = out['raw_ft2'] * (1 + waste_pct / 100.0)
    out['yd2'] = math.ceil(out['ft2'] / 9)
    return out


# ══════════════════════════════════════════════════════════════════
#  GITHUB DETAIL SHEET CONFIG  — update GITHUB_BRANCH when you
#  cut a new branch; everything else stays the same.
# ══════════════════════════════════════════════════════════════════
GITHUB_OWNER  = "hduggan72-source"
GITHUB_REPO   = "UGD-Crate-Storage-Calculator"
GITHUB_BRANCH = "Pricing_Engine_v1"
GITHUB_FOLDER = "Details"
GITHUB_PAT    = os.environ.get("GITHUB_PAT", "")   # set in Render environment

# ── File list cache (avoids repeated GitHub API calls) ──
_details_cache      = []          # cached list of filenames
_details_cache_time = 0.0         # epoch timestamp of last fetch
_CACHE_TTL_SECONDS  = 600         # refresh every 10 minutes

# ── Internal Document Library cache (full Details folder, all filetypes) ──
_internal_lib_cache      = []
_internal_lib_cache_time = 0.0

# ── ASTM F2787 Live Load Model constants ──
# Faithful port of the verified "AQUACELL Loading Model_AquaCell_v1.xlsx" workbook
# (AquaCell Model - Truck / AquaCell Model - Outrigger / Data & Calculations sheets).
# Read cell-by-cell (formulas, not just values) on 2026-07-02. Two things this
# fixes vs. the old hardcoded version:
#   1. IM (Dynamic Allowance Factor) is NOT a fixed 24.75% — it's a formula
#      that depends on cover depth: IM(%) = 33*(1-0.125*depth_ft) for depth_ft
#      <= 8 ft, else 0%. 24.75% was only ever correct at exactly 24 in cover.
#   2. The projected-area spread and the "LLl" term now match the workbook's
#      three-tier depth model (< 18 in / 18 in-to-overlap / > overlap) with
#      per-truck-type transverse (wo) / longitudinal (lo) spread dimensions,
#      instead of a single symmetric (tire + cover*LLDF) approximation.
_LL_m    = 1.2      # Multiple Presence Factor, ASTM F2787 Section A1.2.1 (fixed)
_LL_LLDF = 1.15      # Live Load Distribution Factor, granular fill, Section A1.3.1 (fixed)
_LL_gLL  = 1.75      # Live load minimum FoS, Section A1.3 (fixed)
_LL_gDL  = 1.95      # Dead load minimum FoS, Section 7.3 (fixed)
_LL_FILL_PCF_DEFAULT = 120.0   # workbook's default unit weight of fill above AquaCell


def _ll_dynamic_allowance_pct(cover_in):
    """IM (%), Section A1.2.2 — depth-dependent, capped at 0 beyond 8 ft cover."""
    cover_ft = cover_in / 12.0
    if cover_ft > 8.0:
        return 0.0
    return 33.0 * (1.0 - 0.125 * cover_ft)


def _ll_wo_single_tire(cover_in):
    """Transverse (wo) spread, single-tire wheel — H-10."""
    if cover_in <= 18.0:
        return cover_in + 10.0
    elif cover_in <= 62.0:
        return _LL_LLDF * cover_in + 10.0
    else:
        return _LL_LLDF * (cover_in + 10.0 - (cover_in - 62.0) / 2.0)


def _ll_wo_dual_tire(cover_in):
    """Transverse (wo) spread, dual-tire wheel — HS-20 / HS-25."""
    if cover_in <= 18.0:
        return cover_in + 20.0
    elif cover_in <= 52.0:
        return _LL_LLDF * cover_in + 20.0
    else:
        return _LL_LLDF * (cover_in + 20.0 - (cover_in - 52.0) / 2.0)


def _ll_lo_tandem(cover_in):
    """Longitudinal (lo) spread, tandem-axle configuration."""
    if cover_in <= 18.0:
        return cover_in + 10.0
    elif cover_in <= 38.0:
        return _LL_LLDF * cover_in + 10.0
    else:
        return _LL_LLDF * (cover_in + 10.0 - (cover_in - 38.0) / 2.0)


def _ll_lo_not_tandem(cover_in):
    """Longitudinal (lo) spread, single/non-tandem axle configuration (no overlap cap in source)."""
    if cover_in <= 18.0:
        return cover_in + 10.0
    else:
        return _LL_LLDF * cover_in + 10.0


# ══════════════════════════════════════════════════════════════════
#  MIN / MAX COVER TABLE — Wavin AQ-100-08 Rev 2 (4/1/2026),
#  "AquaCell Cover & Burial Depths - Standard & EX Models"
#  Read directly from the drawing, not OCR'd from a corrupted scan.
#  Max cover figures are explicitly stated on the drawing as applying
#  to a SINGLE-LAYER tank; for multi-layer tanks the drawing states the
#  window of application "may be limited" without giving an exact
#  number, and directs you to contact Wavin directly.
# ══════════════════════════════════════════════════════════════════
_MIN_MAX_COVER_TABLE = {
    'SC': {
        'H10':  {'min_in': 12, 'max_ft': 14.4},
        'HS20': {'min_in': 18, 'max_ft': 14.4},
        'HS25': {'min_in': 30, 'max_ft': 14.1},
    },
    'EX': {
        'H10':  {'min_in': 12, 'max_ft': 26.2},
        'HS20': {'min_in': 16, 'max_ft': 26.2},
        'HS25': {'min_in': 22, 'max_ft': 26.1},
    },
}
# Used only by calculators that have no traffic-load context of their own
# (Outrigger) — the most conservative (smallest) single-layer max cover
# across all three AASHTO ratings for that configuration, since there's
# no way to know which traffic rating actually governs for those loads.
_CONSERVATIVE_MAX_COVER_FT = {
    'SC': min(v['max_ft'] for v in _MIN_MAX_COVER_TABLE['SC'].values()),
    'EX': min(v['max_ft'] for v in _MIN_MAX_COVER_TABLE['EX'].values()),
}


def calc_astm_f2787_truck(traffic_load, cover_depth_ft, config, fill_pcf=_LL_FILL_PCF_DEFAULT):
    """
    Full ASTM F2787 Truck Load Model — faithful port of the verified workbook.
    Returns a detail dict with every intermediate value shown in the workbook,
    or None if cover_depth_ft is invalid.
    """
    if cover_depth_ft is None or cover_depth_ft <= 0:
        return None

    cover_in = cover_depth_ft * 12.0
    im_pct   = _ll_dynamic_allowance_pct(cover_in)

    if traffic_load == 'H10':
        axle_lbs    = 16000.0
        tire_dims   = '10" x 10"'
        tire_area   = 100.0
        axle_config = 'Single Axle'
        wo_spread   = _ll_wo_single_tire(cover_in)
        lo_spread   = _ll_lo_not_tandem(cover_in)
    elif traffic_load == 'HS25':
        axle_lbs    = 40000.0
        tire_dims   = '10" x 20"'
        tire_area   = 200.0
        axle_config = 'Single Axle'
        wo_spread   = _ll_wo_dual_tire(cover_in)
        lo_spread   = _ll_lo_not_tandem(cover_in)
    else:  # HS20 (default) — switches to a tandem-axle model above 38 in of cover
        traffic_load = 'HS20'
        tandem       = cover_in > 38.0
        axle_lbs     = 25000.0 if tandem else 32000.0
        tire_dims    = '10" x 20"'
        tire_area    = 200.0
        axle_config  = 'Tandem Axle' if tandem else 'Single Axle'
        wo_spread    = _ll_wo_dual_tire(cover_in)
        lo_spread    = _ll_lo_tandem(cover_in) if tandem else _ll_lo_not_tandem(cover_in)

    wheel_lbs = axle_lbs / 2.0
    proj_area = wo_spread * lo_spread

    ll_local_lbs    = 64.0 * tire_area / 144.0
    ll_trans_lbs    = wheel_lbs * _LL_m * (1.0 + im_pct / 100.0)
    factored_ll_lbs = ll_local_lbs + ll_trans_lbs
    ll_psi = (factored_ll_lbs / proj_area) if proj_area > 0 else None

    dl_psi       = (fill_pcf / 1728.0) * cover_in
    max_str      = 70.0 if config == 'SC' else 100.0
    # Verified per-traffic-load max cover (AQ-100-08 Rev 2) — NOT a flat
    # 20/30 ft by config. This is the single-layer figure; see the
    # dashboard's Min Cover / Burial Depth calculator for the multi-layer
    # caveat, which this simpler truck-load calculator doesn't carry.
    max_cover_ft = _MIN_MAX_COVER_TABLE[config][traffic_load]['max_ft']

    total_press = (ll_psi or 0.0) + dl_psi
    fos_live = round(max_str / total_press, 2) if total_press > 0 else None
    fos_dead = round(max_str / dl_psi, 2) if dl_psi > 0 else None

    return {
        'traffic_load':     traffic_load,
        'axle_lbs':         round(axle_lbs, 1),
        'axle_config':      axle_config,
        'wheel_lbs':        round(wheel_lbs, 1),
        'tire_dims':        tire_dims,
        'tire_area_in2':    round(tire_area, 1),
        'cover_in':         round(cover_in, 2),
        'cover_ft':         round(cover_depth_ft, 3),
        'fill_pcf':         fill_pcf,
        'im_pct':           round(im_pct, 3),
        'wo_spread_in':     round(wo_spread, 3),
        'lo_spread_in':     round(lo_spread, 3),
        'proj_area_in2':    round(proj_area, 2),
        'll_local_lbs':     round(ll_local_lbs, 2),
        'll_trans_lbs':     round(ll_trans_lbs, 2),
        'factored_ll_lbs':  round(factored_ll_lbs, 2),
        'll_psi':           round(ll_psi, 3) if ll_psi is not None else None,
        'dl_psi':           round(dl_psi, 3),
        'config':           config,
        'max_strength_psi': max_str,
        'max_cover_ft':     max_cover_ft,
        'fos_live':         fos_live,
        'fos_dead':         fos_dead,
        'min_fos_live':     _LL_gLL,
        'min_fos_dead':     _LL_gDL,
        'status_live':      ('PASS' if (fos_live is not None and fos_live >= _LL_gLL) else ('FAIL' if fos_live is not None else 'N/A')),
        'status_dead':      ('PASS' if (fos_dead is not None and fos_dead >= _LL_gDL) else ('FAIL' if fos_dead is not None else 'N/A')),
    }


def calc_live_load_fos(traffic_load, cover_depth_ft, config):
    """
    Thin wrapper preserving the original 4-tuple return shape
    (ll_psi, dl_psi, fos_live_load, fos_dead_load) used by the existing
    single-tank and multi-tank routes. All logic now lives in
    calc_astm_f2787_truck(); this just unpacks it.
    """
    d = calc_astm_f2787_truck(traffic_load, cover_depth_ft, config)
    if d is None:
        return None, None, None, None
    return d['ll_psi'], d['dl_psi'], d['fos_live'], d['fos_dead']


def calc_outrigger_load(total_weight_lbs, pad_shape, pad_length_in, pad_width_in, pad_diameter_in,
                         cover_depth_ft, fill_pcf, load_factor_pct, config):
    """
    AquaCell Outrigger Load Model — faithful port of the verified workbook
    (AquaCell Model - Outrigger / Data & Calculations sheets).

    Note: the source workbook computes a Safety Factor for the outrigger
    load but does NOT state a minimum required value anywhere on any sheet
    (unlike the Truck model's explicit gammaLL=1.75 / gammaDL=1.95). This
    function therefore returns the calculated FoS with no PASS/FAIL judgment
    baked in — that threshold should come from you, not be invented here.
    """
    if cover_depth_ft is None or cover_depth_ft <= 0:
        return {'error': 'Enter a valid cover depth.'}
    if total_weight_lbs is None or total_weight_lbs <= 0:
        return {'error': 'Enter a valid total vehicle/equipment weight.'}

    cover_in = cover_depth_ft * 12.0

    if pad_shape == 'Circular':
        if not pad_diameter_in or pad_diameter_in <= 0:
            return {'error': 'Enter a valid outrigger pad diameter.'}
        contact_area = math.pi * (pad_diameter_in ** 2) / 4.0
        proj_area    = math.pi * ((pad_diameter_in + cover_in) ** 2) / 4.0
    else:
        pad_shape = 'Rectangular'
        if not pad_length_in or not pad_width_in or pad_length_in <= 0 or pad_width_in <= 0:
            return {'error': 'Enter valid outrigger pad length and width.'}
        contact_area = pad_length_in * pad_width_in
        proj_area    = (pad_length_in + cover_in) * (pad_width_in + cover_in)

    factored_psi = (total_weight_lbs * (load_factor_pct / 100.0) / proj_area) if proj_area > 0 else None
    dl_psi       = (fill_pcf / 1728.0) * cover_in
    max_str      = 70.0 if config == 'SC' else 100.0
    # Outrigger loads don't map to an AASHTO traffic rating (H10/HS20/HS25),
    # so there's no single verified max-cover figure for this load type in
    # AQ-100-08. Using the most conservative (smallest) single-layer max
    # cover across all three ratings for this config, clearly flagged as
    # such in the results/PDF disclaimer.
    max_cover_ft = _CONSERVATIVE_MAX_COVER_FT[config]

    total_press = (factored_psi or 0.0) + dl_psi
    fos = round(max_str / total_press, 2) if total_press > 0 else None

    return {
        'pad_shape':        pad_shape,
        'contact_area_in2': round(contact_area, 2),
        'proj_area_in2':    round(proj_area, 2),
        'cover_in':         round(cover_in, 2),
        'cover_ft':         round(cover_depth_ft, 3),
        'fill_pcf':         fill_pcf,
        'load_factor_pct':  load_factor_pct,
        'factored_psi':     round(factored_psi, 3) if factored_psi is not None else None,
        'dl_psi':           round(dl_psi, 3),
        'config':           config,
        'max_strength_psi': max_str,
        'max_cover_ft':     max_cover_ft,
        'fos':              fos,
        'min_fos':          None,
    }


# ══════════════════════════════════════════════════════════════════
#  DESIGN VERIFICATION DASHBOARD — Excavation Slope Calculator
#
#  Soil-type maximum allowable slopes are from OSHA 29 CFR 1926 Subpart P,
#  Appendix B (Sloping and Benching), confirmed directly against osha.gov
#  on 2026-07-02:
#    Type A        = 3/4 : 1  (53°)
#    Type A, short-term (<=24 hr, <=12 ft depth) = 1/2 : 1  (63°)
#    Type B        = 1 : 1    (45°)
#    Type C        = 1.5 : 1  (34°)
#    Stable Rock   = vertical (90°, no slope required)
#  These tabulated slopes apply only up to 20 ft of depth — beyond that,
#  OSHA requires a registered professional engineer's design (App. B is
#  not applicable). Soil classification itself (assigning Type A/B/C) must
#  be performed by a "competent person" per OSHA Appendix A visual/manual
#  tests — this tool does not classify soil, it only applies the tabulated
#  slope once a type is selected.
#
#  Excavation volume uses the prismoidal formula V = (H/6)*(A1+4*Am+A2).
#  This is NOT an approximation for this specific shape: since the
#  excavation's cross-sectional area at any depth z is
#      Area(z) = (L + 2*z*ratio) * (W + 2*z*ratio)
#  — a degree-2 polynomial in z — and the prismoidal formula is exact for
#  any polynomial up to degree 3, the two are mathematically identical
#  here. This was verified by direct integration, not just recalled as a
#  general civil-engineering rule of thumb.
# ══════════════════════════════════════════════════════════════════
_OSHA_SLOPE_RATIOS = {
    'TypeA':            0.75,
    'TypeA_ShortTerm':  0.5,
    'TypeB':            1.0,
    'TypeC':            1.5,
    'StableRock':       0.0,
}
_OSHA_SLOPE_LABELS = {
    'TypeA':            'Type A (\u00be:1, 53\u00b0)',
    'TypeA_ShortTerm':  'Type A \u2014 Short-Term \u226424hr, \u226412ft (\u00bd:1, 63\u00b0)',
    'TypeB':            'Type B (1:1, 45\u00b0)',
    'TypeC':            'Type C (1\u00bd:1, 34\u00b0)',
    'StableRock':       'Stable Rock (vertical, 90\u00b0)',
    'Custom':           'Custom (user-entered ratio)',
}


def calc_excavation_slope(payload):
    config    = payload.get('config', 'SC')
    width_ft  = float(payload.get('width_ft', 0) or 0)
    length_ft = float(payload.get('length_ft', 0) or 0)
    layers    = int(float(payload.get('layers', 1) or 1))
    cover_ft  = float(payload.get('cover_ft', 0) or 0)
    soil_type = payload.get('soil_type', 'TypeB')
    ratio     = float(payload.get('slope_ratio', 1.0) or 0)

    if width_ft <= 0 or length_ft <= 0:
        return {'error': 'Enter a valid tank footprint (width & length).'}
    if ratio < 0:
        return {'error': 'Slope ratio cannot be negative.'}

    cd = CONFIG_DATA.get(config, CONFIG_DATA['SC'])
    layer_heights = cd['layer_heights']
    layers = max(1, min(layers, len(layer_heights)))
    tank_height_ft = layer_heights[layers - 1]

    total_depth_ft = cover_ft + tank_height_ft
    if total_depth_ft <= 0:
        return {'error': 'Enter a valid cover depth.'}

    offset_per_side_ft = total_depth_ft * ratio
    slope_angle_deg = math.degrees(math.atan(1.0 / ratio)) if ratio > 0 else 90.0

    bottom_length_ft = length_ft
    bottom_width_ft  = width_ft
    top_length_ft    = length_ft + 2.0 * offset_per_side_ft
    top_width_ft     = width_ft + 2.0 * offset_per_side_ft
    mid_length_ft     = length_ft + offset_per_side_ft
    mid_width_ft      = width_ft + offset_per_side_ft

    a_bottom = bottom_length_ft * bottom_width_ft
    a_top    = top_length_ft * top_width_ft
    a_mid    = mid_length_ft * mid_width_ft

    volume_cf = (total_depth_ft / 6.0) * (a_bottom + 4.0 * a_mid + a_top)
    volume_cy = volume_cf / 27.0

    warnings = []
    if total_depth_ft > 20.0:
        warnings.append('Excavation depth exceeds 20 ft \u2014 OSHA tabulated slopes (Appendix B) only apply '
                         'up to 20 ft. Excavations deeper than 20 ft require a registered professional '
                         'engineer\u2019s design, not a tabulated slope.')
    if total_depth_ft >= 5.0:
        warnings.append('Excavation is 5 ft or deeper \u2014 OSHA 1926.652 requires a protective system '
                         '(sloping, benching, shoring, or shielding) unless made entirely in stable rock.')
    if soil_type == 'TypeC' and total_depth_ft > 0:
        warnings.append('Benching is not permitted in Type C soil per OSHA Appendix B \u2014 sloping or '
                         'another protective system must be used.')

    return {
        'config':               config,
        'tank_height_ft':       round(tank_height_ft, 3),
        'cover_ft':             round(cover_ft, 2),
        'total_depth_ft':       round(total_depth_ft, 3),
        'soil_type':            soil_type,
        'soil_type_label':      _OSHA_SLOPE_LABELS.get(soil_type, 'Custom (user-entered ratio)'),
        'slope_ratio':          round(ratio, 3),
        'slope_angle_deg':      round(slope_angle_deg, 1),
        'offset_per_side_ft':   round(offset_per_side_ft, 3),
        'bottom_length_ft':     round(bottom_length_ft, 2),
        'bottom_width_ft':      round(bottom_width_ft, 2),
        'top_length_ft':        round(top_length_ft, 2),
        'top_width_ft':         round(top_width_ft, 2),
        'a_bottom_sf':          round(a_bottom, 1),
        'a_mid_sf':             round(a_mid, 1),
        'a_top_sf':             round(a_top, 1),
        'volume_cf':            round(volume_cf, 1),
        'volume_cy':            round(volume_cy, 2),
        'warnings':             warnings,
    }


# ══════════════════════════════════════════════════════════════════
#  DESIGN VERIFICATION DASHBOARD — Stepped Perimeter Backfill Calculator
#
#  This is a FIRST-PRINCIPLES geometric derivation, not a Wavin-verified
#  source. It replaces the source workbook's simplified two-box-difference
#  method (outer footprint x depth minus structure footprint x depth,
#  scaled by an unexplained "40% net" factor) with an exact calculation
#  of the actual staircase-shaped excavated void.
#
#  Model: starting at the structure, the excavation steps outward N times
#  on the way to grade. Each step = one sloped riser (height = step height,
#  running out horizontally at the given slope ratio) topped by a flat
#  bench (width = bench width) -- except the topmost riser, which reaches
#  grade directly with NO trailing bench (a bench sitting above ground
#  level doesn't physically exist). N = ceil(total_depth / step_height);
#  if that doesn't divide evenly, the topmost riser absorbs the remainder
#  (shorter than the others), per your call on rounding.
#
#  Within each riser, the excess cross-sectional area (excavation minus
#  structure) is a degree-2 polynomial in depth -- exactly like the plain
#  Excavation Slope calculator -- so the prismoidal formula
#  V = (h/6)*(A_bottom + 4*A_mid + A_top) is exact for that riser, not an
#  approximation. Summing all risers gives the exact total volume for
#  this geometry. Independently verified against brute-force numerical
#  integration (200,000 slices): matched to within 0.00003%.
#
#  OSHA note: benching is not permitted in Type C soil (29 CFR 1926 Subpart
#  P, Appendix B) -- confirmed directly against osha.gov. Type A/B soils
#  have specific tabulated maximum bench height/width limits in Table B-1;
#  secondary sources gave slightly inconsistent numbers for those specific
#  figures (e.g. 4 ft vs. 5 ft for "subsequent benches"), so this tool
#  does NOT hardcode or enforce a specific bench dimension limit -- it
#  only flags that Type C prohibits benching outright, and directs you to
#  verify your chosen step height/bench width against Table B-1 yourself
#  for Type A/B.
# ══════════════════════════════════════════════════════════════════
_MAX_BACKFILL_STEPS = 500  # sanity cap against a degenerate tiny step height


def _backfill_excess_area(offset_ft, length_ft, width_ft):
    """Excess plan area (excavation minus structure) at a given horizontal offset."""
    return (length_ft + 2.0 * offset_ft) * (width_ft + 2.0 * offset_ft) - length_ft * width_ft


def calc_stepped_backfill(payload):
    config      = payload.get('config', 'SC')
    width_ft    = float(payload.get('width_ft', 0) or 0)
    length_ft   = float(payload.get('length_ft', 0) or 0)
    layers      = int(float(payload.get('layers', 1) or 1))
    cover_ft    = float(payload.get('cover_ft', 0) or 0)
    step_h_ft   = float(payload.get('step_height_ft', 0) or 0)
    bench_w_ft  = float(payload.get('bench_width_ft', 0) or 0)
    soil_type   = payload.get('soil_type', 'TypeB')
    ratio       = float(payload.get('slope_ratio', 1.0) or 0)

    if width_ft <= 0 or length_ft <= 0:
        return {'error': 'Enter a valid tank footprint (width & length).'}
    if step_h_ft <= 0:
        return {'error': 'Enter a valid step height (> 0 ft).'}
    if bench_w_ft < 0 or ratio < 0:
        return {'error': 'Bench width and slope ratio cannot be negative.'}

    cd = CONFIG_DATA.get(config, CONFIG_DATA['SC'])
    layer_heights = cd['layer_heights']
    layers = max(1, min(layers, len(layer_heights)))
    tank_height_ft = layer_heights[layers - 1]

    total_depth_ft = cover_ft + tank_height_ft
    if total_depth_ft <= 0:
        return {'error': 'Enter a valid cover depth.'}

    n_steps = max(1, math.ceil(total_depth_ft / step_h_ft))
    if n_steps > _MAX_BACKFILL_STEPS:
        return {'error': f'Step height too small for this depth — would require {n_steps:,} steps '
                          f'(limit {_MAX_BACKFILL_STEPS}). Enter a larger step height.'}

    total_volume_cf = 0.0
    offset_before = 0.0
    step_rows = []
    for k in range(1, n_steps + 1):
        h_k = step_h_ft if k < n_steps else (total_depth_ft - (n_steps - 1) * step_h_ft)
        offset_top_of_riser = offset_before + ratio * h_k
        a_bot = _backfill_excess_area(offset_before, length_ft, width_ft)
        a_top = _backfill_excess_area(offset_top_of_riser, length_ft, width_ft)
        a_mid = _backfill_excess_area((offset_before + offset_top_of_riser) / 2.0, length_ft, width_ft)
        v_k = (h_k / 6.0) * (a_bot + 4.0 * a_mid + a_top)
        total_volume_cf += v_k
        step_rows.append({
            'step': k,
            'riser_height_ft': round(h_k, 3),
            'offset_start_ft': round(offset_before, 3),
            'offset_end_ft': round(offset_top_of_riser, 3),
            'volume_cf': round(v_k, 1),
        })
        offset_before = offset_top_of_riser + (bench_w_ft if k < n_steps else 0.0)

    total_offset_at_grade = offset_before
    outer_length_ft = length_ft + 2.0 * total_offset_at_grade
    outer_width_ft  = width_ft + 2.0 * total_offset_at_grade
    volume_cy = total_volume_cf / 27.0

    slope_angle_deg = math.degrees(math.atan(1.0 / ratio)) if ratio > 0 else 90.0

    warnings = []
    if total_depth_ft > 20.0:
        warnings.append('Excavation depth exceeds 20 ft — OSHA tabulated slopes/benching (Appendix B) only '
                         'apply up to 20 ft. A registered professional engineer must design excavations '
                         'deeper than 20 ft.')
    if total_depth_ft >= 5.0:
        warnings.append('Excavation is 5 ft or deeper — OSHA 1926.652 requires a protective system '
                         '(sloping, benching, shoring, or shielding) unless made entirely in stable rock.')
    if soil_type == 'TypeC':
        warnings.append('Benching is NOT permitted in Type C soil per OSHA Appendix B — use the '
                         'Excavation Slope (sloping-only) calculator instead for Type C.')
    warnings.append('OSHA Table B-1 sets specific maximum bench height/width limits for Type A and Type B '
                     'soil. This tool does not enforce those specific tabulated dimensions — verify your '
                     'chosen step height and bench width against Table B-1 for your soil type.')

    return {
        'config':                config,
        'tank_height_ft':        round(tank_height_ft, 3),
        'cover_ft':              round(cover_ft, 2),
        'total_depth_ft':        round(total_depth_ft, 3),
        'soil_type':             soil_type,
        'soil_type_label':       _OSHA_SLOPE_LABELS.get(soil_type, 'Custom (user-entered ratio)'),
        'slope_ratio':           round(ratio, 3),
        'slope_angle_deg':       round(slope_angle_deg, 1),
        'step_height_ft':        round(step_h_ft, 3),
        'bench_width_ft':        round(bench_w_ft, 3),
        'n_steps':               n_steps,
        'bottom_length_ft':      round(length_ft, 2),
        'bottom_width_ft':       round(width_ft, 2),
        'total_offset_at_grade_ft': round(total_offset_at_grade, 3),
        'outer_length_ft':       round(outer_length_ft, 2),
        'outer_width_ft':        round(outer_width_ft, 2),
        'volume_cf':             round(total_volume_cf, 1),
        'volume_cy':             round(volume_cy, 2),
        'step_rows':             step_rows,
        'warnings':              warnings,
    }


# ══════════════════════════════════════════════════════════════════
#  DESIGN VERIFICATION DASHBOARD — Min Cover / Burial Depth Calculator
#
#  Uses the verified _MIN_MAX_COVER_TABLE (Wavin AQ-100-08, Rev 2,
#  4/1/2026) directly -- the same table already used to fix the Truck
#  and Outrigger calculators' max_cover_ft. This calculator's whole
#  purpose is to check a proposed cover depth against that table.
#
#  Min cover PASS/FAIL is layer-count-independent (the drawing gives
#  no such caveat for min cover -- it's a top-layer structural
#  concern). Max cover is explicitly a single-layer figure on the
#  drawing; for layers > 1 this returns a CAUTION status rather than
#  a clean PASS/FAIL, per your call.
# ══════════════════════════════════════════════════════════════════
def calc_min_cover_burial(payload):
    config      = payload.get('config', 'SC')
    width_ft    = float(payload.get('width_ft', 0) or 0)
    length_ft   = float(payload.get('length_ft', 0) or 0)
    layers      = int(float(payload.get('layers', 1) or 1))
    cover_ft    = float(payload.get('cover_ft', 0) or 0)
    traffic_load = payload.get('traffic_load', 'HS20')
    if traffic_load not in ('H10', 'HS20', 'HS25'):
        traffic_load = 'HS20'

    if width_ft <= 0 or length_ft <= 0:
        return {'error': 'Enter a valid tank footprint (width & length).'}
    if cover_ft <= 0:
        return {'error': 'Enter a valid cover depth.'}

    cd = CONFIG_DATA.get(config, CONFIG_DATA['SC'])
    layer_heights = cd['layer_heights']
    layers = max(1, min(layers, len(layer_heights)))
    tank_height_ft = layer_heights[layers - 1]

    table_entry = _MIN_MAX_COVER_TABLE[config][traffic_load]
    min_cover_in = table_entry['min_in']
    min_cover_ft = min_cover_in / 12.0
    max_cover_ft = table_entry['max_ft']

    min_status = 'PASS' if cover_ft >= min_cover_ft else 'FAIL'

    if layers == 1:
        max_status = 'PASS' if cover_ft <= max_cover_ft else 'FAIL'
        max_status_label = max_status
    else:
        # Wavin's max-cover figure is explicitly for a single-layer tank.
        # Still compute the comparison (useful reference), but never claim
        # a verified PASS/FAIL for a configuration Wavin didn't tabulate.
        max_status = 'PASS' if cover_ft <= max_cover_ft else 'FAIL'
        max_status_label = 'CAUTION \u2014 NOT WAVIN-VERIFIED FOR MULTI-LAYER'

    warnings = []
    if layers > 1:
        warnings.append(_MULTI_LAYER_MAX_COVER_NOTE)
    if min_status == 'FAIL':
        warnings.append(f'Proposed cover ({cover_ft} ft) is below the {min_cover_ft:.2f} ft '
                         f'({min_cover_in:.0f} in) minimum required for {traffic_load} traffic on '
                         f'{"SC" if config == "SC" else "EX"} \u2014 per Wavin AQ-100-08.')
    if max_status == 'FAIL':
        warnings.append(f'Proposed cover ({cover_ft} ft) exceeds the {max_cover_ft} ft maximum '
                         f'(single-layer) for {traffic_load} traffic on {"SC" if config == "SC" else "EX"} '
                         f'\u2014 per Wavin AQ-100-08.')

    return {
        'config':            config,
        'traffic_load':      traffic_load,
        'tank_height_ft':    round(tank_height_ft, 3),
        'layers':            layers,
        'cover_ft':          round(cover_ft, 3),
        'total_depth_ft':    round(cover_ft + tank_height_ft, 3),
        'min_cover_in':      round(min_cover_in, 1),
        'min_cover_ft':      round(min_cover_ft, 3),
        'max_cover_ft':      round(max_cover_ft, 2),
        'min_status':        min_status,
        'max_status':        max_status,
        'max_status_label':  max_status_label,
        'warnings':          warnings,
    }


_MULTI_LAYER_MAX_COVER_NOTE = (
    'Max cover shown is Wavin\u2019s single-layer figure (AQ-100-08, Rev 2). This tank has more than '
    '1 layer, and Wavin states the window of application "may be limited" for multi-layer tanks '
    'without giving an exact reduced number \u2014 consult Wavin directly before relying on this max '
    'cover figure for a multi-layer design.'
)


# ══════════════════════════════════════════════════════════════════
#  DESIGN VERIFICATION DASHBOARD — Complex Shape Builder (Groundwork)
#
#  Per ROADMAP.md v17: "CRATE BUILDER FOR COMPLEX (ENTER ROW BY ROW,
#  THEN DESIGNATE HOW MANY CRATES IN THE ROW)". This is phase one:
#  the data model and derived-values calc only. No drawing yet.
#
#  A complex (non-rectangular) footprint is built as an ordered list
#  of rows. Each row is one crate-length deep and some whole number
#  of crates wide, indented by some whole number of crates from a
#  shared reference edge. Stacking rows with varying width/offset
#  produces any rectilinear shape (L, T, U, staircase, notch) without
#  needing a separate "subtract" concept -- that's what makes this
#  simpler than a composite-rectangle model. Discrete obstructions
#  (light poles, manhole islands) stay the job of the EXISTING void
#  space entry feature above/below this function, layered on top of
#  whatever outer shape the row builder produces.
#
#  crate_count and offset_crates are both integers -- there's no such
#  thing as a fractional crate; every row's crates must align to the
#  same underlying module grid to actually interlock in the field.
# ══════════════════════════════════════════════════════════════════
_MAX_SHAPE_ROWS = 200  # sanity cap


# ── Envelope → rows converter ──────────────────────────────────────
#  "Fit to footprint" mode. Given a scaled width and length (typically
#  read off a civil plan in Bluebeam), generate a rectangular whole-
#  crate row model that fits INSIDE that footprint (snaps DOWN — never
#  exceeds the entered envelope). The row model produced flows through
#  the exact same verified perimeter/area/drawing math as hand-built
#  rows, so nothing downstream changes.
#
#  IMPORTANT GEOMETRY FACT: MODULE_LEN (3.937) == 2 * MODULE_WID
#  (1.9685) exactly. The AquaCell module is a clean 2:1 rectangle,
#  so both crate orientations tile the same MODULE_WID grid with no
#  fractional columns.
#
#  The downstream row model is fixed at MODULE_LEN-deep rows counted in
#  MODULE_WID columns. The FOOTPRINT RECTANGLE and PERIMETER are
#  identical regardless of crate orientation — only the internal crate
#  TALLY differs. So envelope mode reports BOTH orientation counts and
#  flags which one is active; the drawing's internal grid is schematic
#  (MODULE_LEN strips) and labeled as such.
#
#    orientation 'len_along_length'  (crate long axis runs down the
#        tank length): crate = MODULE_LEN deep x MODULE_WID wide, so
#        every grid cell is one crate → crates = n_rows * n_cols.
#    orientation 'len_along_width'   (crate long axis runs across the
#        tank width): crate = MODULE_WID deep x MODULE_LEN wide →
#        crates = (length // MODULE_WID) * (width // MODULE_LEN).
# ───────────────────────────────────────────────────────────────────
def _envelope_to_rows(width_ft, length_ft):
    n_rows = int(length_ft // MODULE_LEN)   # MODULE_LEN-deep strips down the length
    n_cols = int(width_ft // MODULE_WID)    # MODULE_WID columns across the width
    if n_rows < 1 or n_cols < 1:
        return None

    rows = [{'crate_count': n_cols, 'offset_crates': 0} for _ in range(n_rows)]

    crates_len_along_length = n_rows * n_cols
    rows_b = int(length_ft // MODULE_WID)
    cols_b = int(width_ft // MODULE_LEN)
    crates_len_along_width = rows_b * cols_b

    return {
        'rows': rows,
        'n_rows': n_rows,
        'n_cols': n_cols,
        'crates_len_along_length': crates_len_along_length,
        'crates_len_along_width':  crates_len_along_width,
        'used_width_ft':  round(n_cols * MODULE_WID, 3),
        'used_length_ft': round(n_rows * MODULE_LEN, 3),
    }


# ══════════════════════════════════════════════════════════════════
#  DESIGN VERIFICATION DASHBOARD — Min Distance from Structure
#  (Building / Footing / Retaining-Wall Setback)
#
#  Purpose: where an adjacent foundation, footing, or retaining wall
#  bears DEEPER than a shallow structure but the AquaCell tank base
#  sits deeper still, lateral load from that structure can project
#  down-and-out along a soil failure/influence wedge and bear on the
#  crates. This tool returns the minimum horizontal setback that keeps
#  the tank clear of that wedge.
#
#  Method (ported verbatim from James's internal Wavin
#  "Distance from building" calculator spreadsheet — there is NO
#  standalone Wavin drawing number for this; attribute to the
#  internal method only):
#
#      L_min = (H2 - H1) * tan( (90 - a) deg )
#
#  where
#      H1 = depth of building/footing foundation (ft, below grade)
#      H2 = depth of tank base incl. bedding      (ft, below grade)
#      a  = soil internal shear / friction angle  (deg, from horizontal)
#
#  Equivalent form: L_min = (H2 - H1) / tan(a). The wedge rises from
#  the tank base at angle 'a' above horizontal; the horizontal run
#  over the vertical difference (H2 - H1) is the required setback.
#
#  Edge case (H2 <= H1): the tank base is at or above the foundation
#  base, so the wedge never reaches the tank — L_min = 0 ft, with a
#  note that no setback is required on this basis.
# ══════════════════════════════════════════════════════════════════
def calc_min_distance_structure(payload):
    def _num(key, default):
        # Preserve an explicit 0 (do NOT collapse via `or default`); only fall
        # back to default when the field is genuinely absent/blank/None.
        v = payload.get(key, default)
        if v in (None, ''):
            v = default
        return float(v)

    try:
        h1 = _num('h1_found_depth_ft', 0)   # foundation depth
        h2 = _num('h2_tank_depth_ft', 0)    # tank base depth
        angle = _num('shear_angle_deg', 45) # internal shear angle
    except (TypeError, ValueError):
        return {'error': 'Enter valid numeric values for all fields.'}

    proposed = payload.get('proposed_distance_ft', None)
    try:
        proposed = float(proposed) if proposed not in (None, '', 0, '0') else None
    except (TypeError, ValueError):
        proposed = None

    if h1 < 0 or h2 < 0:
        return {'error': 'Depths must be zero or positive (measured below finish grade).'}
    if angle <= 0 or angle >= 90:
        return {'error': 'Internal shear angle must be between 0 and 90 degrees (exclusive).'}

    depth_diff = h2 - h1
    notes = []

    if depth_diff <= 0:
        # Tank base is at or above the foundation base — wedge cannot reach it.
        l_min = 0.0
        wedge_clears = True
        notes.append(
            'Tank base is at or above the adjacent foundation base (H2 \u2264 H1). The soil '
            'load-influence wedge cannot reach the tank, so no horizontal setback is required '
            'on this basis. Confirm site-specific soils and surcharge conditions with the '
            'Engineer of Record.'
        )
    else:
        wedge_clears = False
        l_min = depth_diff * math.tan(math.radians(90.0 - angle))

    status = None
    margin_ft = None
    if proposed is not None:
        margin_ft = round(proposed - l_min, 3)
        status = 'PASS' if proposed >= l_min - 1e-9 else 'FAIL'
        if status == 'FAIL':
            notes.append(
                f'Proposed horizontal distance ({proposed:.2f} ft) is LESS than the required '
                f'minimum setback ({l_min:.2f} ft). The tank falls within the structure\u2019s '
                f'load-influence wedge \u2014 increase the setback, deepen/underpin the structure, '
                f'or provide a designed shoring / load-transfer solution reviewed by the EoR.'
            )

    return {
        'h1_found_depth_ft':   round(h1, 3),
        'h2_tank_depth_ft':    round(h2, 3),
        'shear_angle_deg':     round(angle, 2),
        'depth_diff_ft':       round(depth_diff, 3),
        'l_min_ft':            round(l_min, 3),
        'l_min_in':            round(l_min * 12.0, 1),
        'wedge_clears':        wedge_clears,
        'proposed_distance_ft': (round(proposed, 3) if proposed is not None else None),
        'margin_ft':           margin_ft,
        'status':              status,
        'notes':               notes,
    }


def calc_complex_shape_builder(payload):
    config = payload.get('config', 'SC')
    layers = int(float(payload.get('layers', 1) or 1))
    mode = payload.get('mode', 'rows')

    # ── Envelope mode: synthesize the row model from a footprint ────
    envelope_meta = None
    if mode == 'envelope':
        try:
            env_w = float(payload.get('envelope_width_ft', 0) or 0)
            env_l = float(payload.get('envelope_length_ft', 0) or 0)
        except (TypeError, ValueError):
            return {'error': 'Envelope width and length must be numbers.'}
        if env_w <= 0 or env_l <= 0:
            return {'error': 'Enter a positive width and length for the footprint.'}

        env = _envelope_to_rows(env_w, env_l)
        if env is None:
            return {'error': 'Footprint is too small to fit even one crate module.'}

        orientation = payload.get('orientation', 'len_along_length')
        if orientation not in ('len_along_length', 'len_along_width'):
            orientation = 'len_along_length'

        rows_in = env['rows']
        envelope_meta = {
            'entered_width_ft':  round(env_w, 3),
            'entered_length_ft': round(env_l, 3),
            'used_width_ft':     env['used_width_ft'],
            'used_length_ft':    env['used_length_ft'],
            'orientation':       orientation,
            'crates_len_along_length': env['crates_len_along_length'],
            'crates_len_along_width':  env['crates_len_along_width'],
        }
    else:
        rows_in = payload.get('rows', [])

    if not isinstance(rows_in, list) or len(rows_in) == 0:
        return {'error': 'Add at least one row to build the shape.'}
    if len(rows_in) > _MAX_SHAPE_ROWS:
        return {'error': f'Too many rows (limit {_MAX_SHAPE_ROWS}).'}

    cd = CONFIG_DATA.get(config, CONFIG_DATA['SC'])
    layer_heights = cd['layer_heights']
    layers = max(1, min(layers, len(layer_heights)))
    tank_height_ft = layer_heights[layers - 1]

    rows = []
    total_crates_layer = 0
    max_extent_crates = 0
    for i, row_in in enumerate(rows_in):
        try:
            crate_count = int(float(row_in.get('crate_count', 0) or 0))
            offset_crates = int(float(row_in.get('offset_crates', 0) or 0))
        except (TypeError, ValueError, AttributeError):
            return {'error': f'Row {i + 1}: crate count and offset must be whole numbers.'}

        if crate_count <= 0:
            return {'error': f'Row {i + 1}: crate count must be at least 1.'}
        if offset_crates < 0:
            return {'error': f'Row {i + 1}: offset cannot be negative.'}

        total_crates_layer += crate_count
        max_extent_crates = max(max_extent_crates, offset_crates + crate_count)
        rows.append({
            'row_index':     i,
            'crate_count':   crate_count,
            'offset_crates': offset_crates,
            'row_width_ft':  round(crate_count * MODULE_WID, 3),
            'row_offset_ft': round(offset_crates * MODULE_WID, 3),
        })

    n_rows = len(rows)
    bounding_width_crates  = max_extent_crates
    bounding_length_crates = n_rows

    # ── Perimeter of the row-union footprint ────────────────────────
    # Each row is a single contiguous horizontal strip spanning crate
    # columns [offset, offset + crate_count). Perimeter = exposed edges
    # of the union of these strips.
    #   • Vertical edges (left/right of a row) run in the LENGTH
    #     direction, each MODULE_LEN long. Because every row is one
    #     contiguous span, each row always exposes exactly its left and
    #     right edge → 2 * MODULE_LEN per row.
    #   • Horizontal edges (top/bottom of a row) run in the WIDTH
    #     direction. A row's top/bottom edge is exposed only where it
    #     does NOT overlap the adjacent row above/below.
    # Verified against brute-force per-crate edge rasterization
    # (rectangle, corner-notch L, and centered-notch traces all match).
    # ASSUMPTION: rows have no internal gaps (data model can't express
    # one). If gapped rows are ever added, the vertical term must be
    # recomputed from exposed spans.
    perim_vertical_ft   = 2.0 * n_rows * MODULE_LEN
    perim_horizontal_ft = 0.0
    for i, r in enumerate(rows):
        lo = r['offset_crates']
        hi = lo + r['crate_count']
        for nb in (i - 1, i + 1):
            if 0 <= nb < n_rows:
                nlo = rows[nb]['offset_crates']
                nhi = nlo + rows[nb]['crate_count']
                overlap = max(0, min(hi, nhi) - max(lo, nlo))
            else:
                overlap = 0
            exposed_cols = r['crate_count'] - overlap
            perim_horizontal_ft += exposed_cols * MODULE_WID

    perimeter_ft = perim_horizontal_ft + perim_vertical_ft

    net_footprint_area_sf     = total_crates_layer * MODULE_WID * MODULE_LEN
    bounding_width_ft         = bounding_width_crates * MODULE_WID
    bounding_length_ft        = bounding_length_crates * MODULE_LEN
    bounding_box_area_sf      = bounding_width_ft * bounding_length_ft
    fill_efficiency_pct       = (net_footprint_area_sf / bounding_box_area_sf * 100.0) if bounding_box_area_sf > 0 else 0.0

    # ── Envelope mode: the per-orientation physical crate tally can
    #    differ from the raw MODULE_WID-column count (grid cells).
    #    Override the reported crate count with the selected
    #    orientation's true tally. The footprint rectangle, perimeter,
    #    and drawing are unchanged — only the count reflects orientation.
    if envelope_meta is not None:
        if envelope_meta['orientation'] == 'len_along_width':
            total_crates_layer = envelope_meta['crates_len_along_width']
        else:
            total_crates_layer = envelope_meta['crates_len_along_length']
        net_footprint_area_sf = total_crates_layer * MODULE_WID * MODULE_LEN
        fill_efficiency_pct = (net_footprint_area_sf / bounding_box_area_sf * 100.0) if bounding_box_area_sf > 0 else 0.0

    total_crates_all_layers = total_crates_layer * layers

    result = {
        'config':                   config,
        'layers':                   layers,
        'mode':                     mode,
        'tank_height_ft':           round(tank_height_ft, 3),
        'rows':                     rows,
        'n_rows':                   n_rows,
        'total_crates_layer':       total_crates_layer,
        'total_crates_all_layers':  total_crates_all_layers,
        'bounding_width_crates':    bounding_width_crates,
        'bounding_length_crates':   bounding_length_crates,
        'bounding_width_ft':        round(bounding_width_ft, 3),
        'bounding_length_ft':       round(bounding_length_ft, 3),
        'net_footprint_area_sf':    round(net_footprint_area_sf, 2),
        'bounding_box_area_sf':     round(bounding_box_area_sf, 2),
        'fill_efficiency_pct':      round(fill_efficiency_pct, 1),
        'perimeter_ft':             round(perimeter_ft, 2),
        'perim_horizontal_ft':      round(perim_horizontal_ft, 2),
        'perim_vertical_ft':        round(perim_vertical_ft, 2),
        'module_wid_ft':            MODULE_WID,
        'module_len_ft':            MODULE_LEN,
    }
    if envelope_meta is not None:
        result['envelope'] = envelope_meta
    return result


# ══════════════════════════════════════════════════════════════════
#  SITE CONCEPT BUILDER  (INTERNAL ONLY — blocked when PRICING_ENABLED
#  is False, i.e. on the client-facing BETA build)
#
#  Merges the Complex Shape Builder and Site Overlay into one
#  "build-a-tank on the plan" rough estimate. This function is the
#  backend for it (Step 1): given one or more tanks built from the
#  Complex Shape Builder row model, return per-tank dimensional data,
#  storage, excavation, and materials, plus project totals.
#
#  Tank geometry comes straight from calc_complex_shape_builder() —
#  the verified row model (crate count, net area, perimeter). Nothing
#  about the shape math is re-derived here.
#
#  EXCAVATION — "Option A", signed off by James 2026-09-27: the
#  excavation footprint is the TRUE outward offset of the tank shape
#  by the perimeter stone width (square/mitered corners), not the
#  bounding box. Computed exactly as the union of every row strip
#  grown by the stone width on all four sides (Minkowski sum with a
#  square). Where a notch is narrower than 2 × stone width, the
#  offsets merge and the notch is dug out — which is what happens in
#  the field. For shapes with no such narrow notch this reduces to
#  area = A + P·d + 4d² and perimeter = P + 8d (the same excavation
#  perimeter default the single/multi-tank Complex Shape path uses).
#
#  Volumes, stone, fabric, and BOM formulas mirror calc_tank()'s
#  complex-shape path (the multi-tank per-tank calc) exactly, fed with
#  the exact row-model area/perimeter instead of a snapped rectangle.
#  calc_tank() itself is NOT called or modified — it serves live
#  multi-tank users.
# ══════════════════════════════════════════════════════════════════
_SCB_TOL = 1e-9
_SCB_MAX_TANKS = 25
# Stone purchase overage — same 10% allowance calc_tank() applies to
# "Total Estimated Stone Backfill Volume (with 10%)". Applied to the stone
# yd³ / tons only; storage credit is always the net (void) volume.
_SCB_STONE_OVERAGE_PCT = 10


def _scb_num(payload, key, default):
    """Float parse where 0 is a valid value — only a missing/blank field
    falls back to the default (never `value or default`)."""
    v = payload.get(key, None)
    if v is None or (isinstance(v, str) and v.strip() == ''):
        return float(default)
    return float(v)


def _scb_bool(payload, key, default=True):
    v = payload.get(key, default)
    if isinstance(v, str):
        return v == '1' or v.lower() == 'true'
    return bool(v)


def _scb_merge_intervals(ivs):
    out = []
    for a, b in sorted(ivs):
        if out and a <= out[-1][1] + _SCB_TOL:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return out


def _scb_overlap_len(A, B):
    """Total overlap length of two merged, sorted interval lists."""
    i = j = 0
    total = 0.0
    while i < len(A) and j < len(B):
        lo = max(A[i][0], B[j][0])
        hi = min(A[i][1], B[j][1])
        if hi > lo:
            total += hi - lo
        if A[i][1] < B[j][1]:
            i += 1
        else:
            j += 1
    return total


def _scb_rect_union(rects):
    """Exact area and perimeter of a union of axis-aligned rectangles
    (x0, y0, x1, y1). Horizontal scanline over the distinct y edges:
    each band's covered x-intervals give its area and its vertical
    perimeter edges; the symmetric difference between adjacent bands'
    coverage gives the horizontal perimeter edges."""
    ys = sorted({round(v, 9) for r in rects for v in (r[1], r[3])})
    bands = [[]]  # empty sentinel band below the shape
    heights = [0.0]
    for y0, y1 in zip(ys, ys[1:]):
        h = y1 - y0
        if h <= _SCB_TOL:
            continue
        mid = (y0 + y1) / 2.0
        ivs = _scb_merge_intervals([(r[0], r[2]) for r in rects if r[1] < mid < r[3]])
        bands.append(ivs)
        heights.append(h)
    bands.append([])  # empty sentinel band above the shape
    heights.append(0.0)

    area = 0.0
    perim = 0.0
    for ivs, h in zip(bands, heights):
        width = sum(b - a for a, b in ivs)
        area += width * h
        perim += 2 * len(ivs) * h
    for lower, upper in zip(bands, bands[1:]):
        wl = sum(b - a for a, b in lower)
        wu = sum(b - a for a, b in upper)
        perim += wl + wu - 2 * _scb_overlap_len(lower, upper)
    return area, perim


def calc_site_concept_tank(payload):
    """One tank of the Site Concept Builder. Payload = the Complex Shape
    Builder inputs (config, layers, mode, rows | envelope_*) plus the
    stone / fabric / accessory inputs below. Returns quantities only —
    no pricing."""
    label = (str(payload.get('label', '') or '')).strip() or 'Tank'

    # Normalize config up front. calc_complex_shape_builder() silently
    # falls back to SC geometry for an unknown value, while the BOM rules
    # below branch on config == 'SC' — an unvalidated 'sc' would mix SC
    # storage with EX base-unit rules.
    config = str(payload.get('config', 'SC') or 'SC').strip().upper()
    if config not in CONFIG_DATA:
        return {'error': f'{label}: configuration must be SC or EX.'}
    # Crate long axis always runs down the tank length in this tool —
    # "long axis across width" was dropped (James, 2026-09-27); rotate the
    # tank 90° on the plan instead. Any orientation sent is ignored.
    payload = dict(payload, config=config, orientation='len_along_length')

    geo = calc_complex_shape_builder(payload)
    if 'error' in geo:
        return {'error': f'{label}: {geo["error"]}'}

    try:
        perimeter_stone_width = _scb_num(payload, 'perimeter_stone_width', 1.0)
        cover_stone           = _scb_num(payload, 'cover_stone', 1.0)
        base_stone            = _scb_num(payload, 'base_stone', 0.333)
        stone_void            = _scb_num(payload, 'stone_void', 0.40)
        geo_waste_pct         = _scb_num(payload, 'geo_waste_pct', 20)
        pipe_connectors       = int(_scb_num(payload, 'pipe_connectors', 0))
        top_adapters_12       = int(_scb_num(payload, 'top_adapters_12', 0))
        top_adapters_16       = int(_scb_num(payload, 'top_adapters_16', 0))
    except (TypeError, ValueError):
        return {'error': f'{label}: stone, fabric, and accessory inputs must be numbers.'}

    if min(perimeter_stone_width, cover_stone, base_stone, stone_void,
           geo_waste_pct, pipe_connectors, top_adapters_12, top_adapters_16) < 0:
        return {'error': f'{label}: inputs cannot be negative.'}
    if stone_void > 1:
        return {'error': f'{label}: stone void must be a fraction (e.g. 0.40), not a percent.'}

    layers = geo['layers']
    cd = CONFIG_DATA.get(config, CONFIG_DATA['SC'])
    void_ratio      = cd['void_ratio']
    side_multiplier = cd['side_multiplier']

    tank_height        = geo['tank_height_ft']
    total_system_depth = base_stone + tank_height + cover_stone

    # ── Tank shape (row model, exact) ────────────────────────────────
    # Area and perimeter are recomputed unrounded here (the builder's
    # returned values are rounded for display) so the storage figures
    # match calc_tank() to the decimal on a plain rectangle.
    # Rows run top-to-bottom down the length (y), crates across the
    # width (x) — same frame the Complex Shape Builder drawing uses.
    d = perimeter_stone_width
    # Normalize to the left-most crate so the drawing frame starts at
    # x = 0 even when every row carries a positive offset.
    min_off = min(r['offset_crates'] for r in geo['rows'])
    tank_rects = []
    for r in geo['rows']:
        x0 = (r['offset_crates'] - min_off) * MODULE_WID
        y0 = r['row_index'] * MODULE_LEN
        tank_rects.append((x0, y0, x0 + r['crate_count'] * MODULE_WID, y0 + MODULE_LEN))
    width_crates  = max(r['offset_crates'] + r['crate_count'] for r in geo['rows']) - min_off
    length_crates = geo['n_rows']
    bbox_w = max(r[2] for r in tank_rects)
    bbox_l = max(r[3] for r in tank_rects)
    bbox_area = bbox_w * bbox_l

    # Drawn voids (the "Draw Void" tool) — optional, same tank-local frame
    # tank_rects already uses (no shift/flip needed here, unlike the DXF
    # export's separate paper-space convention). Validated with the same
    # rigor as download_dxf()'s complex_voids parsing.
    void_rects_in = payload.get('voids', []) or []
    if not isinstance(void_rects_in, list):
        return {'error': f'{label}: void geometry must be a list.'}
    if len(void_rects_in) > _MAX_SHAPE_ROWS:
        return {'error': f'{label}: too many voids (limit {_MAX_SHAPE_ROWS}).'}
    void_rects = []
    for v in void_rects_in:
        if (not isinstance(v, (list, tuple)) or len(v) != 4
                or any(isinstance(n, bool) or not isinstance(n, (int, float)) for n in v)):
            return {'error': f'{label}: each void must be [x0, y0, x1, y1].'}
        vx0, vy0, vx1, vy1 = (round(float(n), 4) for n in v)
        if vx1 <= vx0 or vy1 <= vy0:
            return {'error': f'{label}: a void has non-positive width/length.'}
        # Clamped to the tank's own bounding box — defensive, a void can't
        # remove area outside the tank it was drawn on.
        vx0, vy0 = max(vx0, 0.0), max(vy0, 0.0)
        vx1, vy1 = min(vx1, bbox_w), min(vy1, bbox_l)
        if vx1 > vx0 and vy1 > vy0:
            void_rects.append((vx0, vy0, vx1, vy1))

    # Every row clipped around any overlapping voids — a no-op per row when
    # void_rects is empty, so crates_layer/num_crates/tank_area/tank_perim
    # below need no separate "has voids" branch; they're simply correct
    # either way.
    clipped_rects = []
    for row in tank_rects:
        clipped_rects.extend(_clip_row_by_voids(row, void_rects))
    if void_rects and not clipped_rects:
        return {'error': f'{label}: void geometry removes the entire footprint.'}

    crates_layer = sum(round((x1 - x0) / MODULE_WID) for (x0, y0, x1, y1) in clipped_rects)
    num_crates   = crates_layer * layers
    tank_area    = crates_layer * MODULE_WID * MODULE_LEN
    # Area removed by voids — excavation itself stays full footprint below
    # (voids are dug and re-filled), only the tank/stone credit shrinks.
    void_area = sum((x1 - x0) * (y1 - y0) for (x0, y0, x1, y1) in tank_rects) - tank_area

    _, tank_perim = _scb_rect_union(clipped_rects)
    excav_rects = [(x0 - d, y0 - d, x1 + d, y1 + d) for (x0, y0, x1, y1) in tank_rects]
    excav_area, excav_perim = _scb_rect_union(excav_rects)

    # Rows that share no crate column with the row above form separate
    # pieces — still calculated, but flagged so it isn't a silent typo.
    warnings = []
    for a, b in zip(geo['rows'], geo['rows'][1:]):
        lo = max(a['offset_crates'], b['offset_crates'])
        hi = min(a['offset_crates'] + a['crate_count'], b['offset_crates'] + b['crate_count'])
        if hi <= lo:
            warnings.append(f'Rows {a["row_index"]} and {b["row_index"]} do not overlap — '
                            'the tank is drawn as separate pieces.')

    # ── Volumes & storage (mirrors calc_tank complex path) ──────────
    gross_tank_vol  = tank_area * tank_height
    tank_storage    = gross_tank_vol * void_ratio
    total_excav_vol = excav_area * total_system_depth
    stone_env_vol   = total_excav_vol - gross_tank_vol

    stone_top_gross   = excav_area * cover_stone
    # Perimeter stone is excavation minus tank minus the void's own area —
    # the void earns no stone credit either (same "by others" treatment the
    # non-positional Void Space Entry already applies), while top/base
    # stone and the purchased stone envelope volume below are unaffected
    # (they blanket the full excavation footprint regardless of the void).
    stone_perim_gross = (excav_area - tank_area - void_area) * tank_height
    stone_base_gross  = excav_area * base_stone
    stone_top_net     = stone_top_gross * stone_void
    stone_perim_net   = stone_perim_gross * stone_void
    stone_base_net    = stone_base_gross * stone_void
    stone_top_included   = _scb_bool(payload, 'stone_top_included')
    stone_perim_included = _scb_bool(payload, 'stone_perim_included')
    stone_base_included  = _scb_bool(payload, 'stone_base_included')
    stone_storage = ((stone_top_net   if stone_top_included   else 0.0) +
                     (stone_perim_net if stone_perim_included else 0.0) +
                     (stone_base_net  if stone_base_included  else 0.0))
    total_storage = tank_storage + stone_storage

    # Stone is still placed when its storage credit is excluded, so the
    # purchase quantity stays gross (same as calc_tank).
    stone_factor = 1 + _SCB_STONE_OVERAGE_PCT / 100.0
    stone_yd3  = stone_env_vol * stone_factor / 27
    stone_tons = stone_env_vol * stone_factor * 100 / 2000

    # ── Materials (mirrors calc_tank) ────────────────────────────────
    side_plates = round(tank_perim * (layers * side_multiplier) / 5.17)
    if config == 'SC':
        base_units    = num_crates
        bottom_plates = crates_layer
    else:
        base_units    = num_crates * 2
        bottom_plates = 0
    geo_factor = 1 + geo_waste_pct / 100.0
    geo_tank_sf  = (2 * tank_area + tank_perim * tank_height) * geo_factor
    geo_stone_sf = (2 * excav_area + excav_perim * total_system_depth) * geo_factor

    bom = _scb_bom({
        'base_units': base_units, 'side_plates': side_plates, 'bottom_plates': bottom_plates,
        'pipe_connectors': pipe_connectors, 'top_adapters_12': top_adapters_12,
        'top_adapters_16': top_adapters_16,
    })

    return {
        'label':  label,
        'config': config,
        'layers': layers,
        'mode':   geo['mode'],
        'warnings': warnings,
        # Dimensional
        'tank_height_ft':         round(tank_height, 3),
        'total_system_depth_ft':  round(total_system_depth, 3),
        'n_rows':                 geo['n_rows'],
        'bounding_width_ft':      round(bbox_w, 3),
        'bounding_length_ft':     round(bbox_l, 3),
        'bounding_width_crates':  width_crates,
        'bounding_length_crates': length_crates,
        'tank_footprint_sf':      round(tank_area, 2),
        'tank_perimeter_ft':      round(tank_perim, 2),
        'fill_efficiency_pct':    round(tank_area / bbox_area * 100.0, 1) if bbox_area > 0 else 0.0,
        'crates_layer':           crates_layer,
        'num_crates':             num_crates,
        # Excavation (Option A — true offset)
        'perimeter_stone_width_ft':  round(perimeter_stone_width, 3),
        'excavation_area_sf':        round(excav_area, 2),
        'excavation_perimeter_ft':   round(excav_perim, 2),
        'excavation_bbox_width_ft':  round(bbox_w + 2 * d, 3),
        'excavation_bbox_length_ft': round(bbox_l + 2 * d, 3),
        'excavation_vol_cf':         round(total_excav_vol, 1),
        'excavation_vol_cy':         round(total_excav_vol / 27, 1),
        # Storage
        'tank_storage_cf':  round(tank_storage, 1),
        'stone_storage_cf': round(stone_storage, 1),
        'total_storage_cf': round(total_storage, 1),
        'stone_top_gross_cf':   round(stone_top_gross, 1),
        'stone_top_net_cf':     round(stone_top_net, 1),
        'stone_perim_gross_cf': round(stone_perim_gross, 1),
        'stone_perim_net_cf':   round(stone_perim_net, 1),
        'stone_base_gross_cf':  round(stone_base_gross, 1),
        'stone_base_net_cf':    round(stone_base_net, 1),
        'stone_top_included':   stone_top_included,
        'stone_perim_included': stone_perim_included,
        'stone_base_included':  stone_base_included,
        # Stone & fabric
        'cover_stone_ft': round(cover_stone, 3),
        'base_stone_ft':  round(base_stone, 3),
        'stone_void':     round(stone_void, 4),
        'stone_env_cf':   round(stone_env_vol, 1),
        'stone_yd3':      round(stone_yd3, 1),
        'stone_tons':     round(stone_tons, 2),
        'stone_overage_pct': _SCB_STONE_OVERAGE_PCT,
        'geo_waste_pct':  round(geo_waste_pct, 1),
        # Fabric quantities already include the waste % (tank, envelope and
        # total are each multiplied by it). Reported in sf; yd² kept for
        # any existing consumer.
        'geotextile_tank_sf':   round(geo_tank_sf, 1),
        'geotextile_stone_sf':  round(geo_stone_sf, 1),
        'geotextile_total_sf':  round(geo_tank_sf + geo_stone_sf, 1),
        'geotextile_tank_yd2':  round(geo_tank_sf / 9, 1),
        'geotextile_stone_yd2': round(geo_stone_sf / 9, 1),
        'geotextile_total_yd2': round((geo_tank_sf + geo_stone_sf) / 9, 1),
        # Materials (official quantities — contingency is NOT in here)
        'bom': bom,
        'contingency_recommended': _scb_contingency(base_units),
        # Drawing data for the plan overlay (ft, tank-local frame:
        # x across width from the left-most crate, y down the length
        # from row 0). The excavation outline is the union of these.
        'tank_rects_ft':       [[round(v, 4) for v in r] for r in clipped_rects],
        # Unclipped row geometry (pre-void) — kept separately because the
        # single-tank calculator's own DXF export (complex_rows) already
        # clips rows around complex_voids itself; exporting the already-
        # clipped tank_rects_ft there would double-clip (harmless since
        # it's idempotent, but needlessly fragile).
        'full_tank_rects_ft':  [[round(v, 4) for v in r] for r in tank_rects],
        'excavation_rects_ft': [[round(v, 4) for v in r] for r in excav_rects],
        'voids_ft':            [[round(v, 4) for v in r] for r in void_rects],
        # Complex Shape inputs that make the single / multi-tank
        # calculators reproduce this tank (JSON export → import).
        'calculator_import': _scb_calculator_import(
            crates_layer, width_crates, tank_area, tank_perim, excav_area, excav_perim,
            side_plates, layers * side_multiplier),
    }


def _scb_calculator_import(crates_layer, width_crates, tank_area, tank_perim,
                           excav_area, excav_perim, side_plates, plate_factor):
    """Complex Shape fields for the single / multi-tank calculators.

    Those calculators take a scaled area plus ONE known dimension, derive
    the other dimension (area / known) and snap BOTH down to whole crate
    modules. A stepped shape has no single width × length, so choose an
    equivalent crate grid a × b with a·b == crates per layer (a = the
    divisor of the crate count nearest the bounding width) and pad the
    known dimension and area up by < 0.001 so the floor() snap lands on
    exactly a × b — float noise can never drop a crate. Crate count, BOM,
    snapped area and fabric then match this tank exactly; perimeter and
    excavation values are passed through at 3 decimals (the calculators'
    input step); the tank perimeter is nudged in 0.001 steps, if needed,
    so the receiving calculator rounds to the same side-plate count.
    Storage can differ by
    up to ~0.3% because calc_tank() rounds the snapped width / length to
    2 decimals before computing its perimeter-stone volume."""
    n = int(crates_layer)
    divisors = [d for d in range(1, n + 1) if n % d == 0]
    a = min(divisors, key=lambda d: (abs(d - width_crates), -d))
    b = n // a
    known = (math.floor(a * MODULE_WID * 1000) + 1) / 1000.0
    scaled = (math.floor(known * b * MODULE_LEN * 1000) + 1) / 1000.0

    # Side plates = round(perimeter x layers x multiplier / 5.17) is an
    # integer step function; display rounding of the perimeter can cross
    # a .5 boundary, so verify and nudge.
    perim = round(tank_perim, 3)
    for k in range(0, 41):
        for sign in (1, -1):
            cand = round(perim + sign * 0.001 * k, 3)
            if round(cand * plate_factor / 5.17) == side_plates:
                perim = cand
                break
        else:
            continue
        break
    return {
        'complex_scaled_area': scaled,
        'complex_known_dim':   known,
        'complex_tank_perim':  perim,
        'complex_excav_area':  round(excav_area, 3),
        'complex_excav_perim': round(excav_perim, 3),
        'crates_known': a,
        'crates_other': b,
        'footprint_sf': round(tank_area, 2),
    }


def _scb_contingency(base_units):
    """RECOMMENDED contingency base units: round base units up to the next
    full pallet (CEILING(base/56) × 56 − base — CLAUDE.md §4 formula).
    Kept OUTSIDE the official BOM and totals on purpose (James,
    2026-10-06): this concept report only recommends it; the actual
    contingency is calculated, adjusted and recommended on the priced
    quote."""
    qty = max(0, math.ceil(base_units / _MT_PALLETS['base']) * _MT_PALLETS['base'] - base_units)
    return {'qty': qty, 'weight_lbs': round(qty * _MT_WEIGHTS['base'], 1)}


def _scb_bom(qtys):
    """Per-item qty, weight, pallets — same pallet/weight tables and
    ceil-to-pallet rule as the multi-tank cumulative BOM. Official
    quantities only: contingency is reported separately
    (see _scb_contingency)."""
    keys = {
        'base_units': 'base', 'side_plates': 'side', 'bottom_plates': 'bottom',
        'pipe_connectors': 'pipe', 'top_adapters_12': 'adapter12',
        'top_adapters_16': 'adapter16',
    }
    out = {}
    for item, key in keys.items():
        qty = int(qtys.get(item, 0) or 0)
        out[item] = {
            'qty':        qty,
            'weight_lbs': round(qty * _MT_WEIGHTS[key], 1),
            'pallets':    math.ceil(qty / _MT_PALLETS[key]) if qty > 0 else 0,
        }
    return out


def calc_site_concept(payload):
    """Site Concept Builder — all tanks on the plan + project totals."""
    tanks_in = payload.get('tanks', [])
    if not isinstance(tanks_in, list) or len(tanks_in) == 0:
        return {'error': 'Add at least one tank.'}
    if len(tanks_in) > _SCB_MAX_TANKS:
        return {'error': f'Too many tanks (limit {_SCB_MAX_TANKS}).'}

    tanks = []
    for i, t in enumerate(tanks_in):
        if not isinstance(t, dict):
            return {'error': f'Tank {i + 1}: invalid input.'}
        t = dict(t)
        if not str(t.get('label', '') or '').strip():
            t['label'] = f'Tank {i + 1}'
        r = calc_site_concept_tank(t)
        if 'error' in r:
            return r
        tanks.append(r)

    sum_keys = ['num_crates', 'tank_footprint_sf', 'excavation_area_sf', 'excavation_vol_cf',
                'excavation_vol_cy', 'tank_storage_cf', 'stone_storage_cf', 'total_storage_cf',
                'stone_yd3', 'stone_tons', 'geotextile_tank_sf', 'geotextile_stone_sf',
                'geotextile_total_sf', 'geotextile_tank_yd2', 'geotextile_stone_yd2',
                'geotextile_total_yd2']
    totals = {k: round(sum(t[k] for t in tanks), 2) for k in sum_keys}
    qtys = {item: sum(t['bom'][item]['qty'] for t in tanks) for item in tanks[0]['bom']}
    totals['bom'] = _scb_bom(qtys)
    # Official total weight — excludes the recommended contingency.
    totals['total_weight_lbs'] = round(sum(v['weight_lbs'] for v in totals['bom'].values()), 1)
    # Recommended contingency for the project: one pallet round-up of the
    # COMBINED base units (as multi-tank cumulative_bom() does) — summing
    # each tank's own round-up would overstate it. Not part of the totals.
    totals['contingency_recommended'] = _scb_contingency(qtys['base_units'])
    totals['tank_count'] = len(tanks)
    totals['stone_overage_pct'] = _SCB_STONE_OVERAGE_PCT
    # Fabric waste can differ tank to tank — report the distinct values so
    # the project total is labelled honestly.
    totals['geo_waste_pcts'] = sorted({t['geo_waste_pct'] for t in tanks})

    return {'tanks': tanks, 'totals': totals}


# ══════════════════════════════════════════════════════════════════
#  VOID SPACE ENTRY  (Complex Shape mode)
#  Open areas inside the tank footprint (concrete islands, light
#  poles, monuments, etc.) that the tank must form around.
#    • Void dims snap UP to whole crate modules (must fully clear
#      the obstruction) — the main footprint snaps DOWN.
#    • Snapped void area is subtracted from the tank footprint.
#    • Void perimeter is added to the tank perimeter (interior
#      walls take side plates).
#    • The ENTIRE void footprint earns ZERO storage credit — no
#      ring, no core split, no separation fabric. The contractor
#      backfills the void with whatever they like (native, stone,
#      mix); it is reported as "Void Fill Required (by others)" =
#      total void area × tank height. Base/cover stone are unaffected
#      (they always run the full excavation footprint).
# ══════════════════════════════════════════════════════════════════

def parse_void_spaces(form, perimeter_stone_width, tank_height):
    MODULE_WID = 1.9685
    MODULE_LEN = 3.937
    enabled = form.get('void_enabled', '0') == '1'

    voids = []
    total_area = total_perim = 0.0
    total_crates_layer = 0

    if enabled:
        i = 0
        while f'void_area_{i}' in form:
            area_in  = float(form.get(f'void_area_{i}', 0) or 0)
            dim_in   = float(form.get(f'void_dim_{i}', 0) or 0)
            perim_in = float(form.get(f'void_perim_{i}', 0) or 0)
            label    = (form.get(f'void_label_{i}', '') or '').strip() or f'Void {i+1}'
            if area_in > 0 and dim_in > 0:
                other_dim = area_in / dim_in
                # Snap UP — a crate may not remain inside the obstruction.
                # 1e-9 epsilon prevents float error bumping exact multiples.
                crates_w  = math.ceil(dim_in    / MODULE_WID - 1e-9)
                crates_l  = math.ceil(other_dim / MODULE_LEN - 1e-9)
                snapped_w = crates_w * MODULE_WID
                snapped_l = crates_l * MODULE_LEN
                v_area    = snapped_w * snapped_l
                v_perim   = perim_in if perim_in > 0 else 2 * (snapped_w + snapped_l)
                voids.append({
                    'label':        label,
                    'area_in':      area_in,
                    'dim_in':       dim_in,
                    'perim_in':     perim_in,
                    'other_dim':    round(other_dim, 3),
                    'snapped_w':    round(snapped_w, 3),
                    'snapped_l':    round(snapped_l, 3),
                    'crates_w':     crates_w,
                    'crates_l':     crates_l,
                    'crates_layer': crates_w * crates_l,
                    'snapped_area': round(v_area, 2),
                    'perim_used':   round(v_perim, 2),
                })
                total_area         += v_area
                total_perim        += v_perim
                total_crates_layer += crates_w * crates_l
            i += 1

    active    = enabled and total_area > 0
    fill_vol  = total_area * tank_height   # full void column — no storage credit

    return {
        'enabled':            enabled,
        'active':             active,
        'voids':              voids,
        'total_area':         total_area,
        'total_perim':        total_perim,
        'total_crates_layer': total_crates_layer,
        'fill_vol':           fill_vol,
    }

_VOID_INERT = {
    'enabled': False, 'active': False, 'voids': [],
    'total_area': 0.0, 'total_perim': 0.0, 'total_crates_layer': 0, 'fill_vol': 0.0,
}


@app.route('/', methods=['GET', 'POST'])
def index():
    results = None
    form_data = {}

    if request.method == 'POST':
        project_name = request.form.get('project_name', '')
        project_num  = request.form.get('project_num', '')
        location     = request.form.get('location', '')
        client       = request.form.get('client', '')
        estimator    = request.form.get('estimator', '')
        estimator_email = request.form.get('estimator_email', '')
        config       = request.form.get('config', 'SC')
        layers       = int(request.form.get('layers', 3))
        surface_elev      = float(request.form.get('surface_elev', 0) or 0)
        tank_bottom_elev  = float(request.form.get('tank_bottom_elev', 0) or 0)
        traffic_load      = request.form.get('traffic_load', 'HS20')
        known_width       = float(request.form.get('known_width', 0) or 0)
        known_length      = float(request.form.get('known_length', 0) or 0)
        tank_perimeter    = request.form.get('tank_perimeter', '').strip()
        perimeter_stone_width = float(request.form.get('perimeter_stone_width', 1.0) or 1.0)
        cover_stone       = float(request.form.get('cover_stone', 1.0) or 1.0)
        base_stone        = float(request.form.get('base_stone', 0.333) or 0.333)
        min_storage       = float(request.form.get('min_storage', 0) or 0)
        stone_void        = float(request.form.get('stone_void', 0.40) or 0.40)
        geoWaste          = int(request.form.get('geoWaste', 10) or 10)
        pipe_connectors   = int(request.form.get('pipe_connectors', 0) or 0)
        top_adapters_12   = int(request.form.get('top_adapters_12', 0) or 0)
        top_adapters_16   = int(request.form.get('top_adapters_16', 0) or 0)
        contingency_units    = int(request.form.get('contingency_units', 0) or 0)
        contingency_overridden = request.form.get('contingency_overridden', '0')
        project_notes     = request.form.get('project_notes', '')
        include_stage_storage = True   # always included (Report Options removed from UI)
        include_schematic     = True   # always included when a schematic image is supplied
        stage_increment_in    = int(request.form.get('stage_increment_in', 12) or 12)
        shape_mode            = request.form.get('shape_mode', 'rectangle')

        MODULE_WID = 1.9685
        MODULE_LEN = 3.937

        if config == 'SC':
            layer_heights   = SC_LAYER_HEIGHTS
            void_ratio      = 0.95486
            side_multiplier = 1.312336
        else:
            layer_heights   = EX_LAYER_HEIGHTS
            void_ratio      = 0.92633
            side_multiplier = 1.509186351

        tank_height        = layer_heights[layers-1] if layers <= len(layer_heights) else layer_heights[-1]
        total_system_depth = base_stone + tank_height + cover_stone

        if shape_mode == 'complex':
            complex_scaled_area = float(request.form.get('complex_scaled_area', 0) or 0)
            complex_tank_perim  = float(request.form.get('complex_tank_perim', 0) or 0)
            complex_known_dim   = float(request.form.get('complex_known_dim', 0) or 0)
            complex_excav_area  = float(request.form.get('complex_excav_area', 0) or 0)
            complex_excav_perim = float(request.form.get('complex_excav_perim', 0) or 0)
            other_dim    = complex_scaled_area / complex_known_dim if complex_known_dim > 0 else 0
            crates_known = math.floor(complex_known_dim / MODULE_WID) if complex_known_dim > 0 else 0
            crates_other = math.floor(other_dim / MODULE_LEN) if other_dim > 0 else 0
            snapped_known = crates_known * MODULE_WID
            snapped_other = crates_other * MODULE_LEN
            complex_gross_area = snapped_known * snapped_other

            # ── Void Space Entry ──────────────────────────────────
            vs = parse_void_spaces(request.form, perimeter_stone_width, tank_height)
            complex_tank_area = max(0.0, complex_gross_area - vs['total_area'])
            crates_per_layer  = max(0, crates_known * crates_other - vs['total_crates_layer'])
            effective_perim   = complex_tank_perim + (vs['total_perim'] if vs['active'] else 0.0)

            num_crates        = crates_per_layer * layers
            gross_tank_vol    = complex_tank_area * tank_height
            tank_storage      = gross_tank_vol * void_ratio
            tank_perim_calc   = effective_perim
            side_plates       = round(tank_perim_calc * (layers * side_multiplier) / 5.17)
            if config == 'SC':
                base_units    = num_crates
                bottom_plates = crates_per_layer
            else:
                base_units    = num_crates * 2
                bottom_plates = 0
            # Excavation is FULL footprint — voids are dug and re-filled,
            # so excavation area/perimeter never shrink for voids.
            if complex_excav_area <= 0:
                complex_excav_area = (snapped_known + 2*perimeter_stone_width) * (snapped_other + 2*perimeter_stone_width)
            if complex_excav_perim <= 0:
                complex_excav_perim = complex_tank_perim + 8*perimeter_stone_width
            total_excavation_vol  = complex_excav_area * total_system_depth
            stone_envelope_volume = total_excavation_vol - gross_tank_vol
            # Void core NEVER earns storage credit. When core fill = native
            # it is also excluded from the stone purchase volume.
            # Entire void footprint earns NO storage credit (fill by others).
            void_fill_vol      = vs['fill_vol'] if vs['active'] else 0.0
            stone_storage_env  = max(0.0, stone_envelope_volume - void_fill_vol)
            total_stone_storage   = stone_storage_env * stone_void
            total_storage         = tank_storage + total_stone_storage
            geoTank_raw  = 2*complex_tank_area + effective_perim*tank_height
            geoStone_raw = 2*complex_excav_area + complex_excav_perim*total_system_depth
            geoTank  = round(geoTank_raw  * (1 + geoWaste/100.0), 1)
            geoStone = round(geoStone_raw * (1 + geoWaste/100.0), 1)
            geoTotal = round(geoTank + geoStone, 1)
            used_perimeter = round(effective_perim, 2)
            tank_width     = round(snapped_known, 2)
            tank_length    = round(snapped_other, 2)
        else:
            crates_wide = math.floor(known_width / MODULE_WID)
            crates_long = math.floor(known_length / MODULE_LEN)
            tank_width  = crates_wide * MODULE_WID
            tank_length = crates_long * MODULE_LEN
            num_crates     = crates_wide * crates_long * layers
            gross_tank_vol = num_crates * (MODULE_WID * MODULE_LEN * tank_height / layers)
            tank_storage   = gross_tank_vol * void_ratio
            outer_width  = tank_width  + 2*perimeter_stone_width
            outer_length = tank_length + 2*perimeter_stone_width
            total_excavation_vol  = outer_width * outer_length * total_system_depth
            stone_envelope_volume = total_excavation_vol - gross_tank_vol
            total_stone_storage   = stone_envelope_volume * stone_void
            total_storage         = tank_storage + total_stone_storage
            used_perimeter  = 2 * (tank_width + tank_length)
            tank_perim_calc = float(tank_perimeter) if tank_perimeter else used_perimeter
            side_plates     = round(tank_perim_calc * (layers * side_multiplier) / 5.17)
            if config == 'SC':
                base_units    = num_crates
                bottom_plates = crates_wide * crates_long
            else:
                base_units    = num_crates * 2
                bottom_plates = 0
            tank_top_bottom_area = 2 * tank_width * tank_length
            tank_sides_area      = used_perimeter * tank_height
            geoTank_raw  = tank_top_bottom_area + tank_sides_area
            geoStone_raw = outer_width*outer_length*2 + outer_width*total_system_depth*2 + outer_length*total_system_depth*2
            geoTank  = round(geoTank_raw  * (1 + geoWaste/100.0), 1)
            geoStone = round(geoStone_raw * (1 + geoWaste/100.0), 1)
            geoTotal = round(geoTank + geoStone, 1)
            complex_tank_area = complex_tank_perim = complex_excav_area = complex_excav_perim = None
            complex_gross_area  = None
            vs                  = dict(_VOID_INERT)
            void_fill_vol       = 0.0

        stone_backfill_bulk_ft3  = round(stone_envelope_volume * 1.10, 1)
        stone_backfill_bulk_yd3  = round(stone_backfill_bulk_ft3 / 27, 2)
        stone_backfill_bulk_tons = round(stone_backfill_bulk_ft3 * 100 / 2000, 2)

        if shape_mode == 'complex':
            excav_area_for_layers = complex_excav_area
            tank_footprint        = complex_tank_area
        else:
            excav_area_for_layers = outer_width * outer_length
            tank_footprint        = tank_width * tank_length

        # Entire void footprint is excluded from the Perimeter stone layer —
        # voids get NO storage credit; the contractor fills them (by others).
        _void_area_layers = vs['total_area'] if vs['active'] else 0.0
        stone_top_gross      = round(excav_area_for_layers * cover_stone, 1)
        stone_top_net        = round(stone_top_gross * stone_void, 1)
        stone_perim_gross    = round((excav_area_for_layers - tank_footprint - _void_area_layers) * tank_height, 1)
        stone_perim_net      = round(stone_perim_gross * stone_void, 1)
        stone_base_gross     = round(excav_area_for_layers * base_stone, 1)
        stone_base_net       = round(stone_base_gross * stone_void, 1)
        # Void fill (by others) — full void column at tank height, no credit.
        void_fill_ft3 = round(void_fill_vol, 1) if vs['active'] else 0.0
        void_fill_yd3 = round(void_fill_ft3 / 27, 2)
        stone_layer_total_gross = round(stone_top_gross + stone_perim_gross + stone_base_gross, 1)
        stone_layer_total_net   = round(stone_top_net + stone_perim_net + stone_base_net, 1)

        # ── Geogrid default quantities ────────────────────────────────
        # Top/Cover: excavation area + 2 ft overlap each side, with waste
        # Bottom: tank footprint only, with waste
        # If the estimator already submitted overrides, use those; otherwise auto-calc.
        _geo_overlap = 2.0   # ft beyond excavation perimeter each side
        if shape_mode == 'complex':
            # Complex excavation outline offset 2 ft outward: A + P·d + 4d²
            # (equals (W+2d)(L+2d) for a rectangle).
            _geo_top_area = complex_excav_area + complex_excav_perim*_geo_overlap + 4*_geo_overlap**2
        else:
            _geo_top_area = (outer_width + 2*_geo_overlap) * (outer_length + 2*_geo_overlap)
        _geo_bottom_area = tank_footprint

        _geogrid_top_auto    = math.ceil(_geo_top_area    * (1 + geoWaste/100.0) / 9)
        _geogrid_bottom_auto = math.ceil(_geo_bottom_area * (1 + geoWaste/100.0) / 9)

        # Respect user overrides submitted with the form (blank = first load → use auto)
        _top_raw    = request.form.get('geogrid_top_yd2',    '').strip()
        _bottom_raw = request.form.get('geogrid_bottom_yd2', '').strip()
        geogrid_top_yd2    = int(_top_raw)    if _top_raw    != '' else _geogrid_top_auto
        geogrid_bottom_yd2 = int(_bottom_raw) if _bottom_raw != '' else _geogrid_bottom_auto

        # ── Bottom-fabric toggles (default YES = fabric under that floor) ──
        # '0' = client does not want fabric there. Independent of geogrid:
        # a bottom geogrid also removes the tank-floor fabric (UI locks the
        # tank toggle to NO in that case; the deduction is never applied twice).
        fabric_tank_bottom  = request.form.get('fabric_tank_bottom',  '1') != '0'
        fabric_stone_bottom = request.form.get('fabric_stone_bottom', '1') != '0'
        # Real floor areas (with geotextile waste) used for the deductions.
        geo_tank_floor_ft2  = round(tank_footprint         * (1 + geoWaste/100.0), 1)
        geo_stone_floor_ft2 = round(excav_area_for_layers  * (1 + geoWaste/100.0), 1)

        # ── PT-ROW™ Pre-Treatment Row ─────────────────────────────────
        # Crate void volume per single-layer crate (matches selected config)
        ptrow_enabled      = request.form.get('ptrow_enabled', '0') == '1'
        ptrow_method       = request.form.get('ptrow_method', 'volume')  # 'volume' | 'flow'
        ptrow_crate_vol    = round(MODULE_WID * MODULE_LEN * layer_heights[0] * void_ratio, 4)
        ptrow_layer_ht     = layer_heights[0]
        ptrow_layers       = ptrow_stack_layers(request.form.get('ptrow_layers', 1), layers)
        ptrow_rows         = ptrow_row_count(request.form.get('ptrow_rows', 1))
        ptrow_pos_vol      = round(MODULE_WID * MODULE_LEN * layer_heights[ptrow_layers - 1] * void_ratio, 4)
        ptrow_positions_req = 0
        FLOW_COEFF         = 0.464   # CFS per crate per Wavin PT-ROW™ Sizing Guidance

        ptrow_areas      = []
        ptrow_flow_areas = []
        ptrow_total_crates = 0

        if ptrow_method == 'flow':
            # Flow-based: # crates = CEILING(Q ÷ 0.464)
            fi = 0
            while f'ptrow_flow_cfs_{fi}' in request.form:
                cfs_val = float(request.form.get(f'ptrow_flow_cfs_{fi}', 0) or 0)
                lbl_val = request.form.get(f'ptrow_flow_label_{fi}', f'Area {fi+1}').strip()
                nc = math.ceil(cfs_val / FLOW_COEFF) if FLOW_COEFF > 0 else 0
                ptrow_flow_areas.append({
                    'label':    lbl_val or f'Area {fi+1}',
                    'cfs':      cfs_val,
                    'n_crates': nc * ptrow_layers,
                })
                # Flow-based: no flow credit for stacking, so nc is the footprint count
                ptrow_positions_req += nc
                fi += 1
        else:
            # Volume-based: # crates = CEILING(WQV × pct% ÷ crate_vol)
            idx = 0
            while f'ptrow_wqv_{idx}' in request.form:
                wqv_val = float(request.form.get(f'ptrow_wqv_{idx}', 0) or 0)
                pct_val = float(request.form.get(f'ptrow_pct_{idx}', 10) or 10)
                lbl_val = request.form.get(f'ptrow_label_{idx}', f'Area {idx+1}').strip() or f'Area {idx+1}'
                pt_vol  = round(wqv_val * pct_val / 100.0, 2)
                nc      = math.ceil(pt_vol / ptrow_pos_vol) if ptrow_pos_vol > 0 else 0
                ptrow_areas.append({
                    'label': lbl_val, 'wqv': wqv_val, 'pct': pct_val,
                    'pt_vol': pt_vol, 'n_crates': nc * ptrow_layers,
                })
                ptrow_positions_req += nc
                idx += 1

        # Woven fabric — taco wrap: bottom + 2 long sides + 1 back end
        #   fabric_width  = rows×crate_width + 2×stack_ht + 2×wrap_ext
        #   fabric_length = positions_per_row×crate_length + 2×wrap_ext
        _ptl = ptrow_layout(ptrow_positions_req if ptrow_enabled else 0,
                            ptrow_layers, ptrow_rows, layer_heights, geoWaste)
        ptrow_total_crates = _ptl['crates']
        _ptrow_fab_raw     = _ptl['raw_ft2']
        ptrow_woven_yd2    = _ptl['yd2']
        ptrow_woven_ft2    = round(_ptl['ft2'], 1)
        ptrow_crate_vol    = round(ptrow_crate_vol, 4)

        stage_storage = None
        if include_stage_storage:
            stage_storage = []
            increment_ft = stage_increment_in / 12.0
            top_of_stone = tank_bottom_elev + tank_height + cover_stone
            current_elev = tank_bottom_elev - base_stone
            while current_elev <= top_of_stone + 0.01:
                depth_in_tank  = max(0, min(tank_height, current_elev - tank_bottom_elev))
                tank_vol_at_elev = (depth_in_tank / tank_height) * tank_storage if tank_height > 0 else 0
                depth_in_stone = max(0, min(total_system_depth, current_elev - (tank_bottom_elev - base_stone)))
                stone_vol_at_elev = (depth_in_stone / total_system_depth) * total_stone_storage if total_system_depth > 0 else 0
                stage_storage.append({
                    'elevation_ft': round(current_elev, 2),
                    'tank_storage':  round(tank_vol_at_elev, 1),
                    'stone_storage': round(stone_vol_at_elev, 1),
                    'total_storage': round(tank_vol_at_elev + stone_vol_at_elev, 1)
                })
                current_elev += increment_ft

        cover_depth = round(surface_elev - (tank_bottom_elev + tank_height), 2)
        if traffic_load == 'H10':
            min_cover_req = 1.0
        elif traffic_load == 'HS20':
            min_cover_req = 1.5 if config == 'SC' else 1.33
        elif traffic_load == 'HS25':
            min_cover_req = 2.5 if config == 'SC' else 1.83
        else:
            min_cover_req = 1.0

        max_cover_req  = 14.4 if config == 'SC' else 26.2
        cover_status   = 'PASS' if cover_depth >= min_cover_req else 'FAIL'
        dead_load_psi  = round(cover_stone * 120 / 144, 2)
        max_compressive = 70 if config == 'SC' else 100
        fos_dead       = round(max_compressive / dead_load_psi, 2) if dead_load_psi > 0 else None
        ll_psi, dl_psi_check, fos_live_load, fos_dead_check = calc_live_load_fos(traffic_load, cover_depth, config)
        storage_status = 'PASS' if min_storage <= total_storage else 'FAIL' if min_storage > 0 else None

        # ── CAD layout table export (left-side tables on James's plan sheet) ──
        # Values only — rendered to CSV client-side by exportCadTableCSV().
        # Excavation Volume = System Total gross (full excavation footprint ×
        # total system depth). Layer net = displayed (0.1-rounded) gross ×
        # stone void, matching how the sheet table is filled in by hand.
        # Total Stone / System Total net are summed client-side from the
        # layers whose "In Net Total" box is checked, so they match the screen.
        if shape_mode == 'complex':
            _cad_excav_perim = complex_excav_perim
        else:
            _cad_excav_perim = 2 * (outer_width + outer_length)
        _cad_top_net   = stone_top_gross   * stone_void
        _cad_perim_net = stone_perim_gross * stone_void
        _cad_base_net  = stone_base_gross  * stone_void
        cad_table = {
            'model_type':       f"{config}-{layers}",
            'tank_height':      tank_height,
            'surface_elev':     surface_elev,
            'top_of_stone':     tank_bottom_elev + tank_height + cover_stone,
            'top_of_tank':      tank_bottom_elev + tank_height,
            'tank_bottom':      tank_bottom_elev,
            'base_stone_elev':  tank_bottom_elev - base_stone,
            'tank_width':       tank_width,
            'tank_length':      tank_length,
            'cover_stone':      cover_stone,
            'base_stone':       base_stone,
            'perimeter_width':  perimeter_stone_width,
            'tank_area':        tank_footprint,
            'tank_perimeter':   used_perimeter,
            'excav_area':       excav_area_for_layers,
            'excav_perimeter':  _cad_excav_perim,
            'system_depth':     total_system_depth,
            'excav_volume':     total_excavation_vol,
            'stone_top_gross':  stone_top_gross,   'stone_top_net':   _cad_top_net,
            'stone_perim_gross': stone_perim_gross, 'stone_perim_net': _cad_perim_net,
            'stone_base_gross': stone_base_gross,  'stone_base_net':  _cad_base_net,
            'stone_total_gross': stone_layer_total_gross,
            'tank_gross':       gross_tank_vol,
            'tank_net':         tank_storage,
            'system_gross':     total_excavation_vol,
            'stone_void':       stone_void,
            # Raw areas (no geotextile waste %) — what the CAD table exports.
            # Geogrid top keeps its 2 ft overlap each side; bottom = tank footprint.
            'geo_tank_raw_ft2':   geoTank_raw,
            'geo_stone_raw_ft2':  geoStone_raw,
            'woven_raw_ft2':      _ptrow_fab_raw,
            'grid_top_raw_ft2':   _geo_top_area,
            'grid_bottom_raw_ft2': _geo_bottom_area,
            'geo_tank_floor_raw_ft2':  tank_footprint,
            'geo_stone_floor_raw_ft2': excav_area_for_layers,
        }

        results = {
            'config': config, 'layers': layers,
            'surface_elev': surface_elev, 'tank_bottom_elev': tank_bottom_elev,
            'tank_top_elev': round(tank_bottom_elev + tank_height, 2),
            'cover_depth': cover_depth, 'cover_status': cover_status,
            'max_cover_req': max_cover_req,
            'max_cover_status': 'PASS' if cover_depth <= max_cover_req else 'FAIL',
            'dead_load_psi': dead_load_psi, 'fos_dead': fos_dead,
            'll_psi': ll_psi, 'fos_live_load': fos_live_load, 'traffic_load': traffic_load,
            'tank_width': round(tank_width, 2), 'tank_length': round(tank_length, 2),
            'tank_height': round(tank_height, 2),
            'tank_storage': round(tank_storage, 1),
            'stone_storage': round(total_stone_storage, 1),
            'total_storage': round(total_storage, 1),
            'est_install_hours': round(tank_storage / 1413, 1),
            'recommended_top_adapters': int(tank_storage // 3532),
            'shape_mode': shape_mode,
            'complex_scaled_area':  complex_scaled_area  if shape_mode == 'complex' else None,
            'complex_tank_area':    round(complex_tank_area, 2) if shape_mode == 'complex' else None,
            'complex_tank_perim':   complex_tank_perim   if shape_mode == 'complex' else None,
            'complex_known_dim':    complex_known_dim    if shape_mode == 'complex' else None,
            'complex_snapped_known':round(snapped_known, 3) if shape_mode == 'complex' else None,
            'complex_snapped_other':round(snapped_other, 3) if shape_mode == 'complex' else None,
            'complex_crates_known': crates_known         if shape_mode == 'complex' else None,
            'complex_crates_other': crates_other         if shape_mode == 'complex' else None,
            'complex_excav_area':   round(complex_excav_area, 1)  if shape_mode == 'complex' else None,
            'complex_excav_perim':  round(complex_excav_perim, 1) if shape_mode == 'complex' else None,
            'complex_gross_area':   round(complex_gross_area, 2)  if shape_mode == 'complex' else None,
            'void_enabled':         vs['enabled'],
            'void_active':          vs['active'],
            'void_spaces':          vs['voids'],
            'void_total_area':      round(vs['total_area'], 1),
            'void_total_perim':     round(vs['total_perim'], 1),
            'void_total_crates':    vs['total_crates_layer'],
            'void_fill_ft3':        void_fill_ft3,
            'void_fill_yd3':        void_fill_yd3,
            'used_perimeter': round(used_perimeter, 2),
            'base_units': base_units, 'side_plates': side_plates,
            'bottom_plates': bottom_plates, 'pipe_connectors': pipe_connectors,
            'top_adapters_12': top_adapters_12, 'top_adapters_16': top_adapters_16,
            'contingency_units':    contingency_units,
                'contingency_overridden': contingency_overridden,
            'project_notes': project_notes,
            'stage_storage': stage_storage, 'stage_increment_in': stage_increment_in,
            'min_storage': min_storage if min_storage > 0 else None,
            'storage_status': storage_status,
            'stone_backfill_bulk_ft3': stone_backfill_bulk_ft3,
            'stone_backfill_bulk_yd3': stone_backfill_bulk_yd3,
            'stone_backfill_bulk_tons': stone_backfill_bulk_tons,
            'stone_top_gross': stone_top_gross, 'stone_top_net': stone_top_net,
            'stone_perim_gross': stone_perim_gross, 'stone_perim_net': stone_perim_net,
            'stone_base_gross': stone_base_gross, 'stone_base_net': stone_base_net,
            'stone_layer_total_gross': stone_layer_total_gross,
            'stone_layer_total_net':   stone_layer_total_net,
            'geoTank': geoTank, 'geoStone': geoStone, 'geoTotal': geoTotal,
            'geo_tank_floor_ft2': geo_tank_floor_ft2, 'geo_stone_floor_ft2': geo_stone_floor_ft2,
            'fabric_tank_bottom': fabric_tank_bottom, 'fabric_stone_bottom': fabric_stone_bottom,
            'geoWaste': geoWaste, 'include_schematic': include_schematic,
            'geogrid_top_yd2': geogrid_top_yd2,
            'geogrid_bottom_yd2': geogrid_bottom_yd2,
            'ptrow_enabled':       ptrow_enabled,
            'ptrow_method':        ptrow_method,
            'ptrow_crate_vol':     round(ptrow_crate_vol, 4),
            'ptrow_layer_ht':      round(ptrow_layer_ht, 4),
            'ptrow_areas':         ptrow_areas,
            'ptrow_flow_areas':    ptrow_flow_areas,
            'ptrow_total_crates':  ptrow_total_crates,
            'ptrow_woven_yd2':     ptrow_woven_yd2,
            'ptrow_layers':        ptrow_layers,
            'ptrow_rows':          ptrow_rows,
            'ptrow_tank_layers':   layers,
            'ptrow_woven_ft2':     ptrow_woven_ft2,
            'cad_table':           cad_table,
        }
        form_data = request.form

    return render_template('index.html', results=results, form_data=form_data, pricing_enabled=PRICING_ENABLED)


# ══════════════════════════════════════════════════════════════════
#  COLOR PALETTE & LAYOUT CONSTANTS
# ══════════════════════════════════════════════════════════════════
NAVY   = colors.HexColor('#0f1e3c')
BLUE   = colors.HexColor('#1e3a8a')
DKBLUE = colors.HexColor('#1e40af')
LTBLUE = colors.HexColor('#dbeafe')
GREEN  = colors.HexColor('#15803d')
LTGRN  = colors.HexColor('#dcfce7')
RED    = colors.HexColor('#b91c1c')
GRAY   = colors.HexColor('#64748b')
LGRAY  = colors.HexColor('#f1f5f9')
MGRAY  = colors.HexColor('#e2e8f0')
AMBER  = colors.HexColor('#92400e')
LTAMB  = colors.HexColor('#fef3c7')
WHITE  = colors.white
BLACK  = colors.black

LM = 45           # left margin
RM = 45           # right margin
PW, PH = letter   # 612 x 792
CW = PW - LM - RM # usable content width = 522

# ── Multi-Tank shared constants ──
CONFIG_DATA = {
    'SC': {
        'layer_heights':   SC_LAYER_HEIGHTS,
        'void_ratio':      0.95486,
        'side_multiplier': 1.312336,
        'max_strength':    70,
        'min_cover':       {'H10': 1.0, 'HS20': 1.5,  'HS25': 2.5},
        'max_cover':       14.4,
    },
    'EX': {
        'layer_heights':   EX_LAYER_HEIGHTS,
        'void_ratio':      0.92633,
        'side_multiplier': 1.509186351,
        'max_strength':    100,
        'min_cover':       {'H10': 1.0, 'HS20': 1.33, 'HS25': 1.83},
        'max_cover':       26.2,
    },
}
_MT_PALLETS = { 'base':56, 'side':120, 'bottom':120, 'pipe':60, 'adapter12':20, 'adapter16':12 }
_MT_WEIGHTS = { 'base':25.18, 'side':4.91, 'bottom':7.86, 'pipe':2.70, 'adapter12':11.02, 'adapter16':22.00 }


# ======================================================================
#  DESIGN VERIFICATION DASHBOARD -- Buoyancy / Uplift Calculator
#
#  Built from first-principles geotechnical/structural buoyancy
#  checking. NO verified Wavin-specific source exists for this
#  calculation -- every assumption below was explicitly signed off
#  by James on 2026-07-02:
#    - Critical case = tank EMPTY of stored water while soil is
#      saturated up to the design high groundwater depth.
#    - Soil resisting weight above the tank: user-toggleable between
#      full/saturated unit weight and buoyant/effective unit weight
#      (saturated - 62.4 pcf) for the submerged portion of the soil
#      column. Dry (above-groundwater) soil always uses moist weight.
#    - Minimum required Factor of Safety = 1.25.
#    - Side-wall soil friction is excluded (conservative).
#    - Tank self-weight is a ROUGH APPROXIMATION: crate count (footprint
#      floor-snapped to module grid x layers) x Base Unit weight only.
#      Side/bottom/pipe/adapter weights are NOT included -- self-weight
#      is a minor contributor to resisting force, and this was accepted
#      as a v1 simplification rather than a full BOM port.
#    - Groundwater depth left blank on the frontend is sent as 0 ft
#      (most conservative -- groundwater at grade).
# ======================================================================
_WATER_UNIT_WEIGHT = 62.4   # lb/ft3, fresh water
_BUOYANCY_MIN_FOS   = 1.25

def calc_buoyancy(payload):
    config        = payload.get('config', 'SC')
    width_ft      = float(payload.get('width_ft', 0) or 0)
    length_ft     = float(payload.get('length_ft', 0) or 0)
    layers        = int(float(payload.get('layers', 1) or 1))
    cover_ft      = float(payload.get('cover_ft', 0) or 0)
    gw_depth_ft   = float(payload.get('gw_depth_ft', 0) or 0)
    moist_pcf     = float(payload.get('moist_pcf', 0) or 0)
    sat_pcf       = float(payload.get('sat_pcf', 0) or 0)
    use_buoyant   = bool(payload.get('use_buoyant_soil', False))
    surcharge_psf = float(payload.get('surcharge_psf', 0) or 0)

    cd = CONFIG_DATA.get(config, CONFIG_DATA['SC'])
    layer_heights = cd['layer_heights']
    layers = max(1, min(layers, len(layer_heights)))
    tank_height_ft = layer_heights[layers - 1]

    footprint_area = width_ft * length_ft
    if footprint_area <= 0 or tank_height_ft <= 0:
        return {'error': 'Enter a valid tank footprint (width & length) and layer count.'}
    if moist_pcf <= 0 or sat_pcf <= 0:
        return {'error': 'Enter both a soil moist unit weight and a soil saturated unit weight (pcf).'}

    top_of_tank_depth    = cover_ft
    bottom_of_tank_depth = cover_ft + tank_height_ft

    # -- Submerged height of tank --
    if gw_depth_ft >= bottom_of_tank_depth:
        submerged_height_ft = 0.0
    elif gw_depth_ft <= top_of_tank_depth:
        submerged_height_ft = tank_height_ft
    else:
        submerged_height_ft = bottom_of_tank_depth - gw_depth_ft

    v_submerged = footprint_area * submerged_height_ft
    f_up = _WATER_UNIT_WEIGHT * v_submerged

    # -- Soil column above tank: split dry vs. submerged --
    dry_soil_depth_ft       = max(0.0, min(gw_depth_ft, cover_ft))
    submerged_soil_depth_ft = max(0.0, cover_ft - dry_soil_depth_ft)

    soil_weight_used_pcf = (sat_pcf - _WATER_UNIT_WEIGHT) if use_buoyant else sat_pcf
    soil_weight_used_pcf = max(0.0, soil_weight_used_pcf)

    w_soil_dry       = footprint_area * dry_soil_depth_ft * moist_pcf
    w_soil_submerged = footprint_area * submerged_soil_depth_ft * soil_weight_used_pcf
    w_soil = w_soil_dry + w_soil_submerged

    # -- Tank self-weight (rough approximation -- Base Unit count only) --
    crates_wide = math.floor(width_ft  / MODULE_WID)
    crates_long = math.floor(length_ft / MODULE_LEN)
    crate_count = crates_wide * crates_long * layers
    w_tank = crate_count * _MT_WEIGHTS['base']

    # -- Surcharge (dead load only -- no live/vehicle load) --
    w_surcharge = surcharge_psf * footprint_area

    f_resist = w_soil + w_tank + w_surcharge

    if f_up <= 0:
        fos = None
        status = 'N/A - NOT SUBMERGED'
    else:
        fos = round(f_resist / f_up, 2)
        status = 'PASS' if fos >= _BUOYANCY_MIN_FOS else 'FAIL'

    return {
        'config':                   config,
        'footprint_area_sf':        round(footprint_area, 1),
        'crates_wide':              crates_wide,
        'crates_long':              crates_long,
        'tank_height_ft':           round(tank_height_ft, 3),
        'top_of_tank_depth_ft':     round(top_of_tank_depth, 2),
        'bottom_of_tank_depth_ft':  round(bottom_of_tank_depth, 2),
        'gw_depth_ft':              round(gw_depth_ft, 2),
        'submerged_height_ft':      round(submerged_height_ft, 3),
        'v_submerged_cf':           round(v_submerged, 1),
        'f_up_lbs':                 round(f_up, 1),
        'dry_soil_depth_ft':        round(dry_soil_depth_ft, 2),
        'submerged_soil_depth_ft':  round(submerged_soil_depth_ft, 2),
        'soil_weight_used_pcf':     round(soil_weight_used_pcf, 1),
        'use_buoyant_soil':         use_buoyant,
        'w_soil_lbs':               round(w_soil, 1),
        'crate_count_approx':       crate_count,
        'w_tank_lbs':               round(w_tank, 1),
        'w_surcharge_lbs':          round(w_surcharge, 1),
        'f_resist_lbs':             round(f_resist, 1),
        'fos':                      fos,
        'min_fos':                  _BUOYANCY_MIN_FOS,
        'status':                   status,
    }


# ══════════════════════════════════════════════════════════════════
#  PDF DRAWING HELPERS
# ══════════════════════════════════════════════════════════════════

def _rule(c, y, lm=LM, rw=CW, thickness=0.4, clr=MGRAY):
    c.setStrokeColor(clr)
    c.setLineWidth(thickness)
    c.line(lm, y, lm + rw, y)

def _section_header(c, y, title):
    """Navy band section label. Returns y below band."""
    band_h = 16
    c.setFillColor(NAVY)
    c.rect(LM, y - band_h + 4, CW, band_h, fill=1, stroke=0)
    c.setFillColor(WHITE)
    c.setFont(_F_HEAD, 8.5)
    _x = LM + 6
    if title.startswith('\u25a0'):          # ■ marker — drawn as a square, not a glyph
        c.rect(_x, y - band_h + 8, 5.5, 5.5, fill=1, stroke=0)
        _x += 12
        title = title.lstrip('\u25a0 ')
    c.drawString(_x, y - band_h + 8, title)
    return y - band_h - 2

def _sub_label(c, y, text):
    """Small all-caps group label (e.g. ELEVATIONS). Returns y below."""
    c.setFillColor(GRAY)
    c.setFont(_F_BOLD, 6.5)
    c.drawString(LM + 5, y - 3, text)
    return y - 11

def _kv_row(c, y, label, value, val_color=BLACK, shade=False):
    """Single label / value row. Returns y below."""
    rh = 13
    if shade:
        c.setFillColor(LGRAY)
        c.rect(LM, y - rh + 3, CW, rh, fill=1, stroke=0)
    c.setFillColor(GRAY)
    c.setFont(_F_REG, 7.5)
    c.drawString(LM + 5, y - 3, label)
    c.setFillColor(val_color)
    c.setFont(_F_BOLD, 7.5)
    c.drawRightString(LM + CW - 5, y - 3, str(value))
    _rule(c, y - rh + 3, thickness=0.25)
    return y - rh

def _kv_row_colored(c, y, label, value, status, shade=False):
    """
    Like _kv_row but value text is GREEN for PASS, RED for FAIL, BLACK otherwise.
    No badge — just colored text.
    """
    col = GREEN if status == 'PASS' else (RED if status == 'FAIL' else BLACK)
    return _kv_row(c, y, label, value, val_color=col, shade=shade)

def _highlight_row(c, y, label, value, bg=LTBLUE, fg=BLUE, label_color=None):
    """Full-width highlighted row (e.g. Total Storage). Returns y below."""
    rh = 16
    c.setFillColor(bg)
    c.rect(LM, y - rh + 3, CW, rh, fill=1, stroke=0)
    c.setFillColor(label_color if label_color else fg)
    c.setFont(_F_BOLD, 8.5)
    c.drawString(LM + 5, y - 3, label)
    c.setFillColor(fg)
    c.setFont(_F_BOLD, 8.5)
    c.drawRightString(LM + CW - 5, y - 3, str(value))
    _rule(c, y - rh + 3, thickness=0.25)
    return y - rh

def _table_header(c, y, cols):
    """
    cols: list of (label, x_abs, col_width, align)
    Draws a DKBLUE band spanning full CW, writes headers. Returns y below.
    """
    rh = 14
    # Always span the full content width from LM
    c.setFillColor(BLUE)
    c.rect(LM, y - rh + 3, CW, rh, fill=1, stroke=0)
    c.setFillColor(WHITE)
    c.setFont(_F_BOLD, 7.5)
    for label, x_abs, col_w, align in cols:
        if align == 'right':
            c.drawRightString(x_abs + col_w, y - 3, label)
        else:
            c.drawString(x_abs, y - 3, label)
    return y - rh

def _table_row(c, y, cells, shade=False):
    """
    cells: list of (text, x_abs, col_width, align, bold, color)
    """
    rh = 13
    if shade:
        c.setFillColor(LGRAY)
        c.rect(LM, y - rh + 3, CW, rh, fill=1, stroke=0)
    for text, x_abs, col_w, align, bold, clr in cells:
        c.setFillColor(clr if clr else BLACK)
        c.setFont(_F_BOLD if bold else _F_REG, 7.5)
        if align == 'right':
            c.drawRightString(x_abs + col_w, y - 3, str(text))
        else:
            c.drawString(x_abs, y - 3, str(text))
    _rule(c, y - rh + 3, thickness=0.25)
    return y - rh

def _table_total_row(c, y, cells, bg, fg):
    """Colored total/summary row for tables."""
    rh = 14
    c.setFillColor(bg)
    c.rect(LM, y - rh + 3, CW, rh, fill=1, stroke=0)
    c.setFillColor(fg)
    c.setFont(_F_BOLD, 8)
    for text, x_abs, col_w, align in cells:
        if align == 'right':
            c.drawRightString(x_abs + col_w, y - 3, str(text))
        else:
            c.drawString(x_abs, y - 3, str(text))
    _rule(c, y - rh + 3, thickness=0.25)
    return y - rh


# ── SC-9 / SC-10 internal-configuration footnote ──────────────────────────────
# SC-9 and SC-10 exist only in internal pricing/design tools; standard Wavin
# documentation stops at SC-8. Any PDF that includes such a tank carries a
# one-line footnote on every page (drawn by _FootnoteCanvas.showPage, so it
# lands on all pages including the last without touching each page builder).
_SC_EXTENDED_FOOTNOTE = (
    "NOTE: SC-9/SC-10 are internal configurations beyond standard Wavin documentation (SC-1 to SC-8); "
    "heights extend SC-8 at 1.3125 ft/layer (not AQ-200-01)."
)

def _sc_extended_footnote(tank_like):
    """Return the footnote text if any tank is SC with > 8 layers, else None.
    tank_like: iterable of dicts carrying 'config' and 'layers' (strings or numbers)."""
    for t in tank_like or []:
        try:
            if str(t.get('config', '')).upper() == 'SC' and int(float(t.get('layers') or 0)) > 8:
                return _SC_EXTENDED_FOOTNOTE
        except (TypeError, ValueError, AttributeError):
            continue
    return None


class _FootnoteCanvas(canvas.Canvas):
    """Canvas that stamps an optional footnote on every page as it is finished.
    on_bar=True  -> white text inside the 30pt navy footer bar (above its text line)
    on_bar=False -> gray text in the bottom margin of free-form quote pages"""
    def __init__(self, *args, footnote=None, on_bar=False, **kwargs):
        super().__init__(*args, **kwargs)
        self._fn_text = footnote
        self._fn_on_bar = on_bar

    def showPage(self):
        if self._fn_text:
            self.saveState()
            self.setFont(_F_OBL, 5.5)
            if self._fn_on_bar:
                self.setFillColor(colors.HexColor('#FFFFFF'))
                self.drawString(LM, 20, self._fn_text)
            else:
                self.setFillColor(colors.HexColor('#555555'))
                self.drawString(28, 8, self._fn_text)
            self.restoreState()
        super().showPage()


def _draw_footer(c, page_num, total_pages, project_name, generated_str):
    """Navy footer bar at the bottom of every page."""
    c.setFillColor(NAVY)
    c.rect(0, 0, PW, 30, fill=1, stroke=0)
    c.setFillColor(WHITE)
    c.setFont(_F_REG, 6.5)
    c.drawString(LM, 10, f'AquaCell V14 System Summary  |  {project_name}  |  {generated_str}')
    c.setFont(_F_BOLD, 6.5)
    c.drawRightString(PW - RM, 10, f'Page {page_num} of {total_pages}')


def _draw_page1_header(c, logo_path, project_name, project_num, location, client, estimator, generated_str):
    """Branded navy header band + project info box. Returns y below."""
    band_h = 64
    c.setFillColor(NAVY)
    c.rect(0, PH - band_h, PW, band_h, fill=1, stroke=0)
    if logo_path and os.path.exists(logo_path):
        try:
            img = ImageReader(logo_path)
            c.drawImage(img, LM, PH - band_h + 8, width=160, height=46,
                        preserveAspectRatio=True, mask='auto')
        except Exception:
            pass
    c.setFillColor(WHITE)
    c.setFont(_F_HEAD, 14)
    c.drawRightString(PW - RM, PH - 24, 'AquaCell® Underground Stormwater System')
    c.setFont(_F_REG, 9)
    c.setFillColor(colors.HexColor('#93c5fd'))
    c.drawRightString(PW - RM, PH - 37, 'Preliminary System Summary — For Engineering Review Only')
    c.setFont(_F_REG, 7)
    c.setFillColor(colors.HexColor('#94a3b8'))
    c.drawRightString(PW - RM, PH - 50, generated_str)

    y = PH - band_h - 6

    # Project info box — 2-column grid (3 rows)
    info_h = 58
    c.setFillColor(LGRAY)
    c.setStrokeColor(MGRAY)
    c.setLineWidth(0.5)
    c.rect(LM, y - info_h, CW, info_h, fill=1, stroke=1)

    col1_x = LM + 10
    col2_x = LM + CW / 2 + 10

    def _pf(lbl, val, x, top_y):
        c.setFillColor(GRAY)
        c.setFont(_F_REG, 6)
        c.drawString(x, top_y - 2, lbl.upper())
        c.setFillColor(BLACK)
        c.setFont(_F_BOLD, 8.5)
        c.drawString(x, top_y - 13, val if val else '—')

    _pf('Project Name',    project_name, col1_x, y - 4)
    _pf('Project Number',  project_num,  col2_x, y - 4)
    _pf('Location',        location,     col1_x, y - 24)
    _pf('Client',          client,       col2_x, y - 24)
    _pf('Estimator',       estimator,    col1_x, y - 44)

    return y - info_h - 8


def _draw_subsequent_header(c, logo_path, project_name, generated_str, section_title):
    """Compact header for pages 2+. Returns starting y."""
    band_h = 36
    c.setFillColor(NAVY)
    c.rect(0, PH - band_h, PW, band_h, fill=1, stroke=0)
    if logo_path and os.path.exists(logo_path):
        try:
            img = ImageReader(logo_path)
            c.drawImage(img, LM, PH - band_h + 4, width=100, height=28,
                        preserveAspectRatio=True, mask='auto')
        except Exception:
            pass
    c.setFillColor(WHITE)
    c.setFont(_F_HEAD, 10)
    c.drawString(LM + 110, PH - 22, section_title)
    c.setFont(_F_REG, 7)
    c.setFillColor(colors.HexColor('#94a3b8'))
    c.drawRightString(PW - RM, PH - 22, f'{project_name}  |  {generated_str}')
    return PH - band_h - 12


def _wrap_disclaimer_lines(text, font_sz=6.5):
    """Word-wrap disclaimer text to CW - 14pt, using pdfmetrics (no canvas needed)."""
    from reportlab.pdfbase.pdfmetrics import stringWidth
    max_w = CW - 14
    # _draw_disclaimer_block() always prints a bold "DISCLAIMER: " lead-in on line 1;
    # include it here so the first line is wrapped with its true width.
    if not text.lstrip().startswith('DISCLAIMER:'):
        text = 'DISCLAIMER: ' + text
    words = text.split()
    lines = []
    cur = ''
    for w in words:
        test = (cur + ' ' + w).strip()
        # Measured in BOLD: some lines (prefix / trigger phrases) are drawn bold,
        # and Nunito Bold is noticeably wider than Regular — measuring the wider
        # face keeps every line inside the box whichever weight it is drawn in.
        if stringWidth(test, _F_BOLD, font_sz) <= max_w:
            cur = test
        else:
            if cur:
                lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    return lines


def _disclaimer_box_height(text, font_sz=6.5, line_h=9, pad=7):
    """Height the disclaimer box will occupy, without drawing anything —
    lets PDF builders reserve exactly the right amount of space above it."""
    return len(_wrap_disclaimer_lines(text, font_sz)) * line_h + pad * 2


def _draw_disclaimer_block(c, y_bottom, disclaimer_lines_raw=None, bold_triggers=None):
    """
    Render the full disclaimer box so its BOTTOM edge sits at y_bottom.
    Returns the y of the top of the box (useful if you need to know how much space it took).
    """
    if disclaimer_lines_raw is None:
        disclaimer_lines_raw = (
            "DISCLAIMER: This calculator provides preliminary, conceptual estimates only and is not a "
            "stamped engineering design. Wavin's assistance in sizing or product selection is advisory "
            "and does not constitute design responsibility or guarantee system performance. The Engineer "
            "of Record (EoR) is solely responsible for verifying all design parameters and site "
            "conditions, including hydrology, structural requirements, soils, environmental factors, and "
            "integration with the overall stormwater system. AquaCell dimensions and assumptions "
            "(including usable storage and unit base areas) follow published product data. "
            "FINAL LAYOUTS, CAPACITIES, AND INSTALLATION DEPTHS MUST BE CONFIRMED BY A LICENSED "
            "PROFESSIONAL ENGINEER using project-specific plans (grading, pipe sizes and materials, "
            "invert elevations, loading conditions, and applicable codes/standards)."
        )
    if bold_triggers is None:
        bold_triggers = ('FINAL LAYOUTS', 'LICENSED PROFESSIONAL', 'INSTALLATION DEPTHS')
    font_sz  = 6.5
    line_h   = 9
    pad      = 7

    lines   = _wrap_disclaimer_lines(disclaimer_lines_raw, font_sz)
    box_h   = len(lines) * line_h + pad * 2
    box_top = y_bottom + box_h

    # Amber box
    c.setFillColor(LTAMB)
    c.setStrokeColor(AMBER)
    c.setLineWidth(0.6)
    c.rect(LM, y_bottom, CW, box_h, fill=1, stroke=1)

    ty = box_top - pad - font_sz + 1
    prefix = 'DISCLAIMER: '
    prefix_w = c.stringWidth(prefix, _F_BOLD, font_sz)

    for i, line in enumerate(lines):
        if i == 0:
            # Bold amber prefix
            c.setFont(_F_BOLD, font_sz)
            c.setFillColor(AMBER)
            c.drawString(LM + pad, ty, prefix)
            # Normal black remainder
            rest = line[len(prefix):] if line.startswith(prefix) else line
            c.setFont(_F_REG, font_sz)
            c.setFillColor(BLACK)
            c.drawString(LM + pad + prefix_w, ty, rest)
        elif any(trig in line for trig in bold_triggers):
            c.setFont(_F_BOLD, font_sz)
            c.setFillColor(BLACK)
            c.drawString(LM + pad, ty, line)
        else:
            c.setFont(_F_REG, font_sz)
            c.setFillColor(BLACK)
            c.drawString(LM + pad, ty, line)
        ty -= line_h

    return box_top


# ══════════════════════════════════════════════════════════════════
#  PDF BUILDER  —  Design Verification Dashboard: Buoyancy / Uplift
# ══════════════════════════════════════════════════════════════════
_BUOYANCY_DISCLAIMER_TEXT = (
    "DISCLAIMER: No verified Wavin source exists for this buoyancy/uplift check. This is a "
    "first-principles geotechnical/structural calculation (empty tank vs. saturated soil at the "
    "design high groundwater elevation) and is not a stamped engineering design. Soil moist and "
    "saturated unit weights shown on this sheet must come from the project's geotechnical report "
    "(soil borings / lab testing by the geotechnical engineer of record) — they are not defaulted "
    "or verified by this tool. Tank self-weight shown is a rough approximation (Base Unit count only) "
    "and does not reflect a full bill of materials. THE ENGINEER OF RECORD IS SOLELY RESPONSIBLE FOR "
    "VERIFYING ALL SOIL PARAMETERS, GROUNDWATER ELEVATIONS, AND THE FINAL BUOYANCY DESIGN using "
    "project-specific geotechnical data and applicable codes/standards."
)
_BUOYANCY_BOLD_TRIGGERS = ('THE ENGINEER OF RECORD', 'VERIFYING ALL SOIL')


def _draw_load_spread_diagram_pdf(c, x, y_top, w, h, top_width_in, cover_in, bottom_width_in, dim_label):
    """
    ReportLab canvas version of the web buildLoadSpreadSVG() diagram — a tire/pad
    contact footprint at grade spreading via 2V:1H distribution through cover
    soil to the wider projected footprint at the AquaCell. Drawn inside the
    box [x, y_top-h, x+w, y_top]. Illustrative, one dimension at a time.
    """
    top_margin = 22
    bottom_margin = 30
    usable_h = h - top_margin - bottom_margin
    grade_y = y_top - top_margin
    tank_y  = grade_y - usable_h

    max_half_w = max(top_width_in, bottom_width_in) / 2.0
    usable_half_w = (w / 2.0) - 12
    scale = usable_half_w / max(max_half_w, 1.0)

    cx = x + w / 2.0
    top_half_px = (top_width_in / 2.0) * scale
    bot_half_px = (bottom_width_in / 2.0) * scale

    # soil column
    c.setFillColor(colors.HexColor('#d6c9a8'))
    c.rect(x, tank_y, w, grade_y - tank_y, fill=1, stroke=0)

    # spread cone (dashed)
    c.setStrokeColor(colors.HexColor('#334155'))
    c.setLineWidth(0.75)
    c.setDash([3, 2])
    c.line(cx - top_half_px, grade_y, cx - bot_half_px, tank_y)
    c.line(cx + top_half_px, grade_y, cx + bot_half_px, tank_y)
    c.setDash([])

    # contact footprint bar at grade
    c.setFillColor(NAVY)
    c.rect(cx - top_half_px, grade_y, top_half_px * 2, 4, fill=1, stroke=0)

    # load arrow (red) down into footprint
    c.setStrokeColor(RED)
    c.setLineWidth(1.25)
    c.line(cx, grade_y + 15, cx, grade_y + 6)
    c.setFillColor(RED)
    p = c.beginPath()
    p.moveTo(cx - 3, grade_y + 6)
    p.lineTo(cx + 3, grade_y + 6)
    p.lineTo(cx, grade_y + 1)
    p.close()
    c.drawPath(p, fill=1, stroke=0)

    # AquaCell band at tank-top depth
    c.setFillColor(colors.HexColor('#cbd5e1'))
    c.setStrokeColor(NAVY)
    c.setLineWidth(0.75)
    c.rect(cx - bot_half_px, tank_y - 8, bot_half_px * 2, 8, fill=1, stroke=1)

    # pressure arrows (green) into the band
    c.setFillColor(GREEN)
    c.setStrokeColor(GREEN)
    c.setLineWidth(1.0)
    for frac in (0.3, 0.5, 0.7):
        ax = cx - bot_half_px + bot_half_px * 2 * frac
        c.line(ax, tank_y + 9, ax, tank_y + 1)
        p2 = c.beginPath()
        p2.moveTo(ax - 2, tank_y + 1)
        p2.lineTo(ax + 2, tank_y + 1)
        p2.lineTo(ax, tank_y - 2)
        p2.close()
        c.drawPath(p2, fill=1, stroke=0)

    # grade line + label
    c.setStrokeColor(colors.HexColor('#1e293b'))
    c.setLineWidth(1.0)
    c.line(x, grade_y, x + w, grade_y)
    c.setFillColor(colors.HexColor('#1e293b'))
    c.setFont(_F_BOLD, 5.5)
    c.drawString(x + 2, grade_y + 2, 'GRADE')

    # dimension labels
    c.setFillColor(NAVY)
    c.setFont(_F_BOLD, 6.5)
    c.drawCentredString(cx, grade_y + 20, f'{top_width_in:.1f} in')
    c.drawCentredString(cx, tank_y - 18, f'{bottom_width_in:.1f} in')
    c.setFillColor(GRAY)
    c.setFont(_F_REG, 5.5)
    c.drawCentredString(cx, tank_y - 27, f'{dim_label} spread at AquaCell')
    c.setFont(_F_REG, 5.5)
    c.drawRightString(x + w - 2, (grade_y + tank_y) / 2 + 4, 'Cover')
    c.drawRightString(x + w - 2, (grade_y + tank_y) / 2 - 4, f'{cover_in / 12.0:.2f} ft')


def _draw_buoyancy_diagram_pdf(c, x, y_top, w, h, r):
    """ReportLab canvas version of the web buoyancy cross-section diagram."""
    top_margin = 20
    bottom_margin = 8
    usable_h = h - top_margin - bottom_margin

    top_tank_depth = r['top_of_tank_depth_ft']
    bot_tank_depth = r['bottom_of_tank_depth_ft']
    gw_depth       = r['gw_depth_ft']

    max_ref = max(bot_tank_depth, gw_depth, 1)
    total_depth_shown = max_ref * 1.2
    px_per_ft = usable_h / total_depth_shown

    def y_at(depth_ft):
        return (y_top - top_margin) - depth_ft * px_per_ft

    box_left  = x + w * 0.16
    box_right = x + w * 0.84
    box_w     = box_right - box_left

    grade_y    = y_at(0)
    top_tank_y = y_at(top_tank_depth)
    bot_tank_y = y_at(bot_tank_depth)
    gw_shown   = min(gw_depth, total_depth_shown)
    gw_y       = y_at(gw_shown)

    soil_dry_bottom_depth = min(gw_depth, top_tank_depth)
    soil_dry_bottom_y = y_at(soil_dry_bottom_depth)
    has_soil_submerged = gw_depth < top_tank_depth

    # dry soil band
    c.setFillColor(colors.HexColor('#d6c9a8'))
    c.rect(box_left, soil_dry_bottom_y, box_w, grade_y - soil_dry_bottom_y, fill=1, stroke=0)

    # submerged soil band
    if has_soil_submerged:
        c.setFillColor(colors.HexColor('#a8967a'))
        c.rect(box_left, top_tank_y, box_w, soil_dry_bottom_y - top_tank_y, fill=1, stroke=0)

    # tank rect + illustrative crate grid
    c.setFillColor(colors.HexColor('#cbd5e1'))
    c.setStrokeColor(NAVY)
    c.setLineWidth(0.85)
    c.rect(box_left, bot_tank_y, box_w, top_tank_y - bot_tank_y, fill=1, stroke=1)
    c.setStrokeColor(colors.HexColor('#94a3b8'))
    c.setLineWidth(0.35)
    for i in range(1, 4):
        gx = box_left + (box_w / 4.0) * i
        c.line(gx, bot_tank_y, gx, top_tank_y)

    # submerged tank tint
    if r.get('submerged_height_ft', 0) > 0:
        sub_top_depth = max(gw_depth, top_tank_depth)
        sub_top_y = y_at(sub_top_depth)
        c.setFillColor(colors.Color(0.23, 0.51, 0.96, alpha=0.28))
        c.rect(box_left, bot_tank_y, box_w, sub_top_y - bot_tank_y, fill=1, stroke=0)

    # groundwater dashed line
    if gw_depth <= total_depth_shown:
        c.setStrokeColor(colors.HexColor('#2563eb'))
        c.setLineWidth(0.85)
        c.setDash([3, 2])
        c.line(box_left - 6, gw_y, box_right + 6, gw_y)
        c.setDash([])
        c.setFillColor(colors.HexColor('#2563eb'))
        c.setFont(_F_REG, 5.5)
        c.drawRightString(box_left - 8, gw_y - 2, 'GW')

    # grade line + label
    c.setStrokeColor(colors.HexColor('#1e293b'))
    c.setLineWidth(1.0)
    c.line(box_left - 12, grade_y, box_right + 12, grade_y)
    c.setFillColor(colors.HexColor('#1e293b'))
    c.setFont(_F_BOLD, 5.5)
    c.drawRightString(box_left - 14, grade_y + 2, 'GRADE')

    # resisting force arrows (green, down into top of tank)
    c.setFillColor(GREEN)
    c.setStrokeColor(GREEN)
    c.setLineWidth(0.9)
    for frac in (0.25, 0.5, 0.75):
        ax = box_left + box_w * frac
        c.line(ax, top_tank_y + 12, ax, top_tank_y + 2)
        p = c.beginPath()
        p.moveTo(ax - 2, top_tank_y + 2)
        p.lineTo(ax + 2, top_tank_y + 2)
        p.lineTo(ax, top_tank_y - 1)
        p.close()
        c.drawPath(p, fill=1, stroke=0)

    # uplift arrows (blue, up into bottom of tank) if submerged
    if r.get('f_up_lbs', 0) > 0:
        blue = colors.HexColor('#2563eb')
        c.setFillColor(blue)
        c.setStrokeColor(blue)
        for frac in (0.25, 0.5, 0.75):
            ax = box_left + box_w * frac
            c.line(ax, bot_tank_y - 12, ax, bot_tank_y - 2)
            p2 = c.beginPath()
            p2.moveTo(ax - 2, bot_tank_y - 2)
            p2.lineTo(ax + 2, bot_tank_y - 2)
            p2.lineTo(ax, bot_tank_y + 1)
            p2.close()
            c.drawPath(p2, fill=1, stroke=0)



def build_buoyancy_pdf(inputs, results, project_name=None):
    """
    Single-page submittal-ready PDF summarizing a buoyancy/uplift calculation.
    inputs:  the raw payload dict sent to calc_buoyancy()
    results: the dict returned by calc_buoyancy()
    Returns a BytesIO buffer positioned at 0.
    """
    buffer = io.BytesIO()
    c = canvas.Canvas(buffer, pagesize=letter)
    generated_str = datetime.datetime.now().strftime('%m/%d/%Y %I:%M %p')

    # ── Header band ──
    band_h = 64
    c.setFillColor(NAVY)
    c.rect(0, PH - band_h, PW, band_h, fill=1, stroke=0)
    logo_path = os.path.join(app.static_folder, 'Wavin logo white.png')
    if logo_path and os.path.exists(logo_path):
        try:
            img = ImageReader(logo_path)
            c.drawImage(img, LM, PH - band_h + 8, width=160, height=46,
                        preserveAspectRatio=True, mask='auto')
        except Exception:
            pass
    c.setFillColor(WHITE)
    c.setFont(_F_HEAD, 14)
    c.drawRightString(PW - RM, PH - 24, 'AquaCell® Design Verification Dashboard')
    c.setFont(_F_REG, 9)
    c.setFillColor(colors.HexColor('#93c5fd'))
    c.drawRightString(PW - RM, PH - 37, 'Buoyancy / Uplift Check — Preliminary, Non-Stamped Calculation')
    c.setFont(_F_REG, 7)
    c.setFillColor(colors.HexColor('#94a3b8'))
    c.drawRightString(PW - RM, PH - 50, generated_str)

    y = PH - band_h - 10

    if project_name:
        c.setFillColor(GRAY)
        c.setFont(_F_BOLD, 9)
        c.drawString(LM, y, f'Project: {project_name}')
        y -= 16

    def draw_section(y_top, title, rows, ncols=2):
        bar_h = 16
        c.setFillColor(BLUE)
        c.rect(LM, y_top - bar_h, CW, bar_h, fill=1, stroke=0)
        c.setFillColor(WHITE)
        c.setFont(_F_HEAD, 9)
        c.drawString(LM + 8, y_top - bar_h + 4, title)

        n = len(rows)
        nrows = math.ceil(n / ncols)
        row_h = 20
        body_h = nrows * row_h + 12
        box_top = y_top - bar_h
        box_bottom = box_top - body_h
        c.setFillColor(LGRAY)
        c.setStrokeColor(MGRAY)
        c.setLineWidth(0.5)
        c.rect(LM, box_bottom, CW, body_h, fill=1, stroke=1)

        col_w = CW / ncols
        for i, (lbl, val) in enumerate(rows):
            col = i % ncols
            row_idx = i // ncols
            x = LM + 10 + col * col_w
            ry = box_top - 14 - row_idx * row_h
            c.setFillColor(GRAY)
            c.setFont(_F_REG, 7)
            c.drawString(x, ry, str(lbl).upper())
            c.setFillColor(BLACK)
            c.setFont(_F_BOLD, 8.5)
            c.drawString(x, ry - 11, str(val))
        return box_bottom - 8

    config_label = 'SC — Standard Capacity' if results.get('config') == 'SC' else 'EX — Extra Strong'
    soil_note    = '(buoyant/effective)' if results.get('use_buoyant_soil') else '(full/saturated)'
    footprint_sf = results.get('footprint_area_sf') or 0
    surcharge_psf = (results.get('w_surcharge_lbs', 0) / footprint_sf) if footprint_sf else 0

    input_rows = [
        ('Configuration',                    config_label),
        ('Footprint (W × L)',                 f"{inputs.get('width_ft')} ft × {inputs.get('length_ft')} ft"),
        ('Layers',                            inputs.get('layers')),
        ('Tank Height',                       f"{results['tank_height_ft']} ft"),
        ('Cover Depth',                       f"{inputs.get('cover_ft')} ft"),
        ('Design High Groundwater Depth',     f"{results['gw_depth_ft']} ft below grade"),
        ('Soil Moist Unit Weight',            f"{inputs.get('moist_pcf')} pcf"),
        ('Soil Saturated Unit Weight',        f"{inputs.get('sat_pcf')} pcf {soil_note}"),
        ('Surcharge Dead Load',                f"{surcharge_psf:.1f} psf"),
    ]
    y = draw_section(y, 'DESIGN INPUTS', input_rows, ncols=2)

    uplift_rows = [
        ('Submerged Tank Height',   f"{results['submerged_height_ft']} ft"),
        ('Submerged Volume',        f"{results['v_submerged_cf']:,.1f} ft³"),
        ('Water Unit Weight',       '62.4 pcf'),
        ('Uplift Force (F_up)',     f"{results['f_up_lbs']:,.1f} lb"),
    ]
    y = draw_section(y, 'UPLIFT FORCE', uplift_rows, ncols=2)

    resist_rows = [
        ('Dry Soil Depth',                  f"{results['dry_soil_depth_ft']} ft"),
        ('Submerged Soil Depth',            f"{results['submerged_soil_depth_ft']} ft"),
        ('Soil Weight (W_soil)',            f"{results['w_soil_lbs']:,.1f} lb"),
        ('Approx. Crate Count',             f"{results['crate_count_approx']:,} ({results['crates_wide']} × {results['crates_long']}/layer)"),
        ('Tank Self-Weight (approx.)',      f"{results['w_tank_lbs']:,.1f} lb"),
        ('Surcharge Dead Load',             f"{results['w_surcharge_lbs']:,.1f} lb"),
        ('Total Resisting Force (F_resist)', f"{results['f_resist_lbs']:,.1f} lb"),
    ]
    y = draw_section(y, 'RESISTING FORCE', resist_rows, ncols=2)

    # ── FoS hero box ──
    fos    = results.get('fos')
    status = results.get('status', 'N/A')
    fos_display = f"{fos:.2f}" if fos is not None else '—'

    if status == 'PASS':
        hero_bg, hero_border, hero_txt = LTGRN, GREEN, GREEN
    elif status == 'FAIL':
        hero_bg, hero_border, hero_txt = colors.HexColor('#fee2e2'), RED, RED
    else:
        hero_bg, hero_border, hero_txt = LGRAY, GRAY, GRAY

    hero_h = 74
    hero_bottom = y - hero_h
    c.setFillColor(hero_bg)
    c.setStrokeColor(hero_border)
    c.setLineWidth(1)
    c.rect(LM, hero_bottom, CW, hero_h, fill=1, stroke=1)
    c.setFillColor(BLACK)
    c.setFont(_F_BOLD, 30)
    c.drawCentredString(PW / 2, hero_bottom + 40, fos_display)
    c.setFillColor(GRAY)
    c.setFont(_F_REG, 8)
    c.drawCentredString(PW / 2, hero_bottom + 26, f"Factor of Safety  (min. required: {results.get('min_fos')})")
    c.setFillColor(hero_txt)
    c.setFont(_F_BOLD, 12)
    c.drawCentredString(PW / 2, hero_bottom + 8, status)

    y = hero_bottom - 10

    # ── Schematic cross-section (sized to use exactly the space available
    #    above the disclaimer, computed from its real wrapped height so the
    #    two never collide regardless of how long the disclaimer text is) ──
    disc_h = _disclaimer_box_height(_BUOYANCY_DISCLAIMER_TEXT)
    disc_top = 40 + disc_h
    available = y - disc_top - 10
    if available >= 90:
        diagram_h = min(available - 16, 170)
        bar_h = 16
        c.setFillColor(BLUE)
        c.rect(LM, y - bar_h, CW, bar_h, fill=1, stroke=0)
        c.setFillColor(WHITE)
        c.setFont(_F_HEAD, 9)
        c.drawString(LM + 8, y - bar_h + 4, 'CROSS-SECTION (NOT TO SCALE)')
        diagram_top = y - bar_h
        diagram_bottom = diagram_top - diagram_h
        c.setFillColor(LGRAY)
        c.setStrokeColor(MGRAY)
        c.setLineWidth(0.5)
        c.rect(LM, diagram_bottom, CW, diagram_h, fill=1, stroke=1)
        diagram_w = 220
        diagram_x = LM + (CW - diagram_w) / 2.0
        _draw_buoyancy_diagram_pdf(c, diagram_x, diagram_top - 6, diagram_w, diagram_h - 10, results)
        y = diagram_bottom - 10

    # ── Disclaimer (anchored at bottom margin) ──
    _draw_disclaimer_block(c, 40, disclaimer_lines_raw=_BUOYANCY_DISCLAIMER_TEXT,
                            bold_triggers=_BUOYANCY_BOLD_TRIGGERS)

    c.showPage()
    c.save()
    buffer.seek(0)
    return buffer


# ══════════════════════════════════════════════════════════════════
#  PDF BUILDER  —  Design Verification Dashboard: Loading Model (Truck)
# ══════════════════════════════════════════════════════════════════
_LOADING_TRUCK_DISCLAIMER_TEXT = (
    "DISCLAIMER: This is a faithful port of Wavin's verified AquaCell Loading Model workbook "
    "(ASTM F2787 Truck Load Model), read cell-by-cell and cross-checked against the workbook's own "
    "example values. It is a preliminary design check, not a stamped engineering design. Assumptions "
    "carried over from the source workbook: only vertical pressure is considered (no side thrust or "
    "moments); creep is not considered; 6 ft between wheels on an axle and 4 ft between tandem axles "
    "(center to center); projected area is based on 2V:1H stress distribution with overlap areas "
    "distributed evenly. THE ENGINEER OF RECORD IS SOLELY RESPONSIBLE FOR VERIFYING ALL LOADING "
    "CONDITIONS, COVER DEPTHS, AND THE FINAL STRUCTURAL DESIGN using project-specific plans and "
    "applicable codes/standards."
)
_LOADING_BOLD_TRIGGERS = ('THE ENGINEER OF RECORD',)


def _draw_section_kv(c, y_top, title, rows, ncols=2):
    """Shared section-table drawer used by the loading-model PDFs (same visual
    language as build_buoyancy_pdf's inline draw_section, factored out here
    since two PDF builders need it)."""
    bar_h = 16
    c.setFillColor(BLUE)
    c.rect(LM, y_top - bar_h, CW, bar_h, fill=1, stroke=0)
    c.setFillColor(WHITE)
    c.setFont(_F_HEAD, 9)
    c.drawString(LM + 8, y_top - bar_h + 4, title)

    n = len(rows)
    nrows = math.ceil(n / ncols)
    row_h = 20
    body_h = nrows * row_h + 12
    box_top = y_top - bar_h
    box_bottom = box_top - body_h
    c.setFillColor(LGRAY)
    c.setStrokeColor(MGRAY)
    c.setLineWidth(0.5)
    c.rect(LM, box_bottom, CW, body_h, fill=1, stroke=1)

    col_w = CW / ncols
    for i, (lbl, val) in enumerate(rows):
        col = i % ncols
        row_idx = i // ncols
        x = LM + 10 + col * col_w
        ry = box_top - 14 - row_idx * row_h
        c.setFillColor(GRAY)
        c.setFont(_F_REG, 7)
        c.drawString(x, ry, str(lbl).upper())
        c.setFillColor(BLACK)
        c.setFont(_F_BOLD, 8.5)
        c.drawString(x, ry - 11, str(val))
    return box_bottom - 8


def _draw_fos_hero(c, y_top, value_display, sub_label, status, hero_h=64):
    """Shared FoS hero box drawer used by the loading-model PDFs."""
    if status == 'PASS':
        bg, border, txt = LTGRN, GREEN, GREEN
    elif status == 'FAIL':
        bg, border, txt = colors.HexColor('#fee2e2'), RED, RED
    else:
        bg, border, txt = LGRAY, GRAY, GRAY

    hero_bottom = y_top - hero_h
    c.setFillColor(bg)
    c.setStrokeColor(border)
    c.setLineWidth(1)
    c.rect(LM, hero_bottom, CW, hero_h, fill=1, stroke=1)
    c.setFillColor(BLACK)
    c.setFont(_F_BOLD, 24)
    c.drawCentredString(PW / 2, hero_bottom + hero_h - 26, value_display)
    c.setFillColor(GRAY)
    c.setFont(_F_REG, 7.5)
    c.drawCentredString(PW / 2, hero_bottom + hero_h - 40, sub_label)
    c.setFillColor(txt)
    c.setFont(_F_BOLD, 11)
    c.drawCentredString(PW / 2, hero_bottom + 8, status)
    return hero_bottom - 8


def build_loading_truck_pdf(inputs, results, project_name=None):
    """Single-page submittal-ready PDF for the ASTM F2787 Truck Load Model."""
    buffer = io.BytesIO()
    c = canvas.Canvas(buffer, pagesize=letter)
    generated_str = datetime.datetime.now().strftime('%m/%d/%Y %I:%M %p')

    band_h = 64
    c.setFillColor(NAVY)
    c.rect(0, PH - band_h, PW, band_h, fill=1, stroke=0)
    logo_path = os.path.join(app.static_folder, 'Wavin logo white.png')
    if logo_path and os.path.exists(logo_path):
        try:
            img = ImageReader(logo_path)
            c.drawImage(img, LM, PH - band_h + 8, width=160, height=46,
                        preserveAspectRatio=True, mask='auto')
        except Exception:
            pass
    c.setFillColor(WHITE)
    c.setFont(_F_HEAD, 14)
    c.drawRightString(PW - RM, PH - 24, 'AquaCell® Design Verification Dashboard')
    c.setFont(_F_REG, 9)
    c.setFillColor(colors.HexColor('#93c5fd'))
    c.drawRightString(PW - RM, PH - 37, f"Loading Model — Truck ({results['traffic_load']}), ASTM F2787")
    c.setFont(_F_REG, 7)
    c.setFillColor(colors.HexColor('#94a3b8'))
    c.drawRightString(PW - RM, PH - 50, generated_str)

    y = PH - band_h - 10
    if project_name:
        c.setFillColor(GRAY)
        c.setFont(_F_BOLD, 9)
        c.drawString(LM, y, f'Project: {project_name}')
        y -= 16

    design_rows = [
        ('Traffic Load',           results['traffic_load']),
        ('Axle Load',              f"{results['axle_lbs']:,.0f} lb ({results['axle_config']})"),
        ('Wheel Load',             f"{results['wheel_lbs']:,.0f} lb"),
        ('Tire Contact Dimensions', results['tire_dims']),
        ('Tire Contact Area',      f"{results['tire_area_in2']:,.1f} in²"),
        ('Configuration',          'SC — Standard' if results['config'] == 'SC' else 'EX — Extra Strong'),
        ('Cover Depth',            f"{results['cover_ft']} ft ({results['cover_in']} in)"),
        ('Unit Weight of Fill',    f"{results['fill_pcf']} pcf"),
    ]
    y = _draw_section_kv(c, y, 'DESIGN TRUCK', design_rows, ncols=2)

    live_rows = [
        ('Dynamic Allowance Factor, IM', f"{results['im_pct']}%"),
        ('Multiple Presence Factor, m',  '1.2'),
        ('Transverse Spread (wo)',       f"{results['wo_spread_in']} in"),
        ('Longitudinal Spread (lo)',     f"{results['lo_spread_in']} in"),
        ('Projected Area',               f"{results['proj_area_in2']:,.1f} in²"),
        ('LLl (local)',                  f"{results['ll_local_lbs']:,.2f} lb"),
        ('LLt (transverse)',             f"{results['ll_trans_lbs']:,.1f} lb"),
        ('Factored Live Load',           f"{results['factored_ll_lbs']:,.1f} lb"),
        ('Factored Live Load Pressure',  f"{results['ll_psi']} psi"),
        ('Dead Load Pressure',           f"{results['dl_psi']} psi"),
        ('Max. Compressive Strength',    f"{results['max_strength_psi']} psi"),
        ('Max. Cover Depth',             f"{results['max_cover_ft']} ft"),
    ]
    y = _draw_section_kv(c, y, 'LIVE LOAD CALCULATION', live_rows, ncols=2)

    fos_live_disp = f"{results['fos_live']:.2f}" if results['fos_live'] is not None else '—'
    fos_dead_disp = f"{results['fos_dead']:.2f}" if results['fos_dead'] is not None else '—'

    hero_w = (CW - 10) / 2.0
    y_before_heroes = y
    # Two side-by-side hero boxes: live (left), dead (right)
    hero_h = 64
    hero_bottom = y_before_heroes - hero_h

    for i, (label, val, status) in enumerate([
        (f"Live Load FoS (min {results['min_fos_live']})", fos_live_disp, results['status_live']),
        (f"Dead Load FoS (min {results['min_fos_dead']})", fos_dead_disp, results['status_dead']),
    ]):
        box_x = LM + i * (hero_w + 10)
        if status == 'PASS':
            bg, border, txt = LTGRN, GREEN, GREEN
        elif status == 'FAIL':
            bg, border, txt = colors.HexColor('#fee2e2'), RED, RED
        else:
            bg, border, txt = LGRAY, GRAY, GRAY
        c.setFillColor(bg)
        c.setStrokeColor(border)
        c.setLineWidth(1)
        c.rect(box_x, hero_bottom, hero_w, hero_h, fill=1, stroke=1)
        c.setFillColor(BLACK)
        c.setFont(_F_BOLD, 22)
        c.drawCentredString(box_x + hero_w / 2, hero_bottom + hero_h - 26, val)
        c.setFillColor(GRAY)
        c.setFont(_F_REG, 7)
        c.drawCentredString(box_x + hero_w / 2, hero_bottom + hero_h - 39, label)
        c.setFillColor(txt)
        c.setFont(_F_BOLD, 10)
        c.drawCentredString(box_x + hero_w / 2, hero_bottom + 8, status)

    y = hero_bottom - 10

    # ── Schematic load-spread cross-sections (transverse + longitudinal,
    #    side by side), sized to use exactly the space available above the
    #    disclaimer so the two never collide regardless of text length ──
    disc_h = _disclaimer_box_height(_LOADING_TRUCK_DISCLAIMER_TEXT)
    disc_top = 40 + disc_h
    available = y - disc_top - 10
    if available >= 90:
        diagram_h = min(available - 16, 150)
        bar_h = 16
        c.setFillColor(BLUE)
        c.rect(LM, y - bar_h, CW, bar_h, fill=1, stroke=0)
        c.setFillColor(WHITE)
        c.setFont(_F_HEAD, 9)
        c.drawString(LM + 8, y - bar_h + 4, 'LOAD SPREAD (NOT TO SCALE)')
        diagram_top = y - bar_h
        diagram_bottom = diagram_top - diagram_h
        c.setFillColor(LGRAY)
        c.setStrokeColor(MGRAY)
        c.setLineWidth(0.5)
        c.rect(LM, diagram_bottom, CW, diagram_h, fill=1, stroke=1)

        # tire_dims is like '10" x 20"' — first number is longitudinal
        # (direction of travel), second is transverse, per the source workbook.
        dims_parts = results['tire_dims'].replace('"', '').split('x')
        lo_top_in = float(dims_parts[0].strip())
        wo_top_in = float(dims_parts[1].strip()) if len(dims_parts) > 1 else lo_top_in

        half_w = (CW - 20) / 2.0
        _draw_load_spread_diagram_pdf(c, LM + 6, diagram_top - 6, half_w - 6, diagram_h - 10,
                                       wo_top_in, results['cover_in'], results['wo_spread_in'], 'Transverse (wo)')
        _draw_load_spread_diagram_pdf(c, LM + half_w + 14, diagram_top - 6, half_w - 6, diagram_h - 10,
                                       lo_top_in, results['cover_in'], results['lo_spread_in'], 'Longitudinal (lo)')
        y = diagram_bottom - 10

    _draw_disclaimer_block(c, 40, disclaimer_lines_raw=_LOADING_TRUCK_DISCLAIMER_TEXT,
                            bold_triggers=_LOADING_BOLD_TRIGGERS)

    c.showPage()
    c.save()
    buffer.seek(0)
    return buffer


# ══════════════════════════════════════════════════════════════════
#  PDF BUILDER  —  Design Verification Dashboard: Loading Model (Outrigger)
# ══════════════════════════════════════════════════════════════════
_LOADING_OUTRIGGER_DISCLAIMER_TEXT = (
    "DISCLAIMER: This is a faithful port of Wavin's verified AquaCell Loading Model workbook "
    "(AquaCell Outrigger Load Model), read cell-by-cell and cross-checked against the workbook's own "
    "example values. It is a preliminary design check, not a stamped engineering design. The source "
    "workbook does NOT state a minimum required Factor of Safety for this outrigger check anywhere — "
    "unlike the Truck model's explicit 1.75/1.95 minimums — so the Factor of Safety on this sheet is "
    "shown as a calculated value only, with no PASS/FAIL judgment applied. Projected area is based on "
    "simple 2V:1H stress distribution; only vertical pressure is considered (no side thrust or moments); "
    "creep is not considered. THE ENGINEER OF RECORD IS SOLELY RESPONSIBLE FOR VERIFYING ALL LOADING "
    "CONDITIONS, COVER DEPTHS, THE APPLICABLE MINIMUM FACTOR OF SAFETY, AND THE FINAL STRUCTURAL DESIGN "
    "using project-specific plans and applicable codes/standards."
)
_LOADING_OUTRIGGER_BOLD_TRIGGERS = ('THE ENGINEER OF RECORD',)


def build_loading_outrigger_pdf(inputs, results, project_name=None):
    """Single-page submittal-ready PDF for the AquaCell Outrigger Load Model."""
    buffer = io.BytesIO()
    c = canvas.Canvas(buffer, pagesize=letter)
    generated_str = datetime.datetime.now().strftime('%m/%d/%Y %I:%M %p')

    band_h = 64
    c.setFillColor(NAVY)
    c.rect(0, PH - band_h, PW, band_h, fill=1, stroke=0)
    logo_path = os.path.join(app.static_folder, 'Wavin logo white.png')
    if logo_path and os.path.exists(logo_path):
        try:
            img = ImageReader(logo_path)
            c.drawImage(img, LM, PH - band_h + 8, width=160, height=46,
                        preserveAspectRatio=True, mask='auto')
        except Exception:
            pass
    c.setFillColor(WHITE)
    c.setFont(_F_HEAD, 14)
    c.drawRightString(PW - RM, PH - 24, 'AquaCell® Design Verification Dashboard')
    c.setFont(_F_REG, 9)
    c.setFillColor(colors.HexColor('#93c5fd'))
    c.drawRightString(PW - RM, PH - 37, 'Loading Model — Outrigger / Crane Pad')
    c.setFont(_F_REG, 7)
    c.setFillColor(colors.HexColor('#94a3b8'))
    c.drawRightString(PW - RM, PH - 50, generated_str)

    y = PH - band_h - 10
    if project_name:
        c.setFillColor(GRAY)
        c.setFont(_F_BOLD, 9)
        c.drawString(LM, y, f'Project: {project_name}')
        y -= 16

    pad_rows = [
        ('Pad Shape',              results['pad_shape']),
        ('Contact Area',           f"{results['contact_area_in2']:,.1f} in²"),
        ('Configuration',          'SC — Standard' if results['config'] == 'SC' else 'EX — Extra Strong'),
        ('Cover Depth',            f"{results['cover_ft']} ft ({results['cover_in']} in)"),
        ('Unit Weight of Fill',    f"{results['fill_pcf']} pcf"),
        ('Outrigger Load Factor',  f"{results['load_factor_pct']}%"),
    ]
    y = _draw_section_kv(c, y, 'OUTRIGGER PAD', pad_rows, ncols=2)

    press_rows = [
        ('Projected Area (spread at AquaCell)', f"{results['proj_area_in2']:,.1f} in²"),
        ('Factored Pressure from Outrigger',    f"{results['factored_psi']} psi"),
        ('Dead Load Pressure',                  f"{results['dl_psi']} psi"),
        ('Max. Compressive Strength',           f"{results['max_strength_psi']} psi"),
        ('Max. Cover Depth',                    f"{results['max_cover_ft']} ft"),
    ]
    y = _draw_section_kv(c, y, 'PRESSURE & SAFETY FACTOR', press_rows, ncols=2)

    fos_disp = f"{results['fos']:.2f}" if results['fos'] is not None else '—'
    y = _draw_fos_hero(c, y, fos_disp, 'Factor of Safety — no minimum specified in source workbook',
                        'INFORMATIONAL ONLY', hero_h=64)

    # ── Schematic load-spread cross-section(s) — two side-by-side (length +
    #    width) for a rectangular pad, one centered (diameter) for circular,
    #    since a circular pad spreads identically in every direction ──
    disc_h = _disclaimer_box_height(_LOADING_OUTRIGGER_DISCLAIMER_TEXT)
    disc_top = 40 + disc_h
    available = y - disc_top - 10
    if available >= 90:
        diagram_h = min(available - 16, 150)
        bar_h = 16
        c.setFillColor(BLUE)
        c.rect(LM, y - bar_h, CW, bar_h, fill=1, stroke=0)
        c.setFillColor(WHITE)
        c.setFont(_F_HEAD, 9)
        c.drawString(LM + 8, y - bar_h + 4, 'LOAD SPREAD (NOT TO SCALE)')
        diagram_top = y - bar_h
        diagram_bottom = diagram_top - diagram_h
        c.setFillColor(LGRAY)
        c.setStrokeColor(MGRAY)
        c.setLineWidth(0.5)
        c.rect(LM, diagram_bottom, CW, diagram_h, fill=1, stroke=1)

        cover_in = results['cover_in']
        if results['pad_shape'] == 'Circular':
            diam_in = float(inputs.get('pad_diameter_in', 0) or 0)
            diagram_w = 220
            diagram_x = LM + (CW - diagram_w) / 2.0
            _draw_load_spread_diagram_pdf(c, diagram_x, diagram_top - 6, diagram_w, diagram_h - 10,
                                           diam_in, cover_in, diam_in + cover_in, 'Diameter')
        else:
            length_in = float(inputs.get('pad_length_in', 0) or 0)
            width_in  = float(inputs.get('pad_width_in', 0) or 0)
            half_w = (CW - 20) / 2.0
            _draw_load_spread_diagram_pdf(c, LM + 6, diagram_top - 6, half_w - 6, diagram_h - 10,
                                           length_in, cover_in, length_in + cover_in, 'Length')
            _draw_load_spread_diagram_pdf(c, LM + half_w + 14, diagram_top - 6, half_w - 6, diagram_h - 10,
                                           width_in, cover_in, width_in + cover_in, 'Width')
        y = diagram_bottom - 10

    _draw_disclaimer_block(c, 40, disclaimer_lines_raw=_LOADING_OUTRIGGER_DISCLAIMER_TEXT,
                            bold_triggers=_LOADING_OUTRIGGER_BOLD_TRIGGERS)

    c.showPage()
    c.save()
    buffer.seek(0)
    return buffer


def _draw_excavation_slope_diagram_pdf(c, x, y_top, w, h, r):
    """
    ReportLab canvas diagram for the excavation slope cross-section: wide
    open cut at grade tapering down via a real (solid-line) slope to the
    narrow AquaCell footprint at the bottom. Unlike the load-spread
    diagrams, these slope lines are the actual excavated ground surface,
    not an illustrative stress-distribution cone — drawn solid, no arrows.
    """
    top_margin = 24
    bottom_margin = 30
    usable_h = h - top_margin - bottom_margin
    grade_y = y_top - top_margin
    tank_y  = grade_y - usable_h

    top_w_in    = r['top_length_ft'] * 12.0
    bottom_w_in = r['bottom_length_ft'] * 12.0
    max_half_w = max(top_w_in, bottom_w_in) / 2.0
    usable_half_w = (w / 2.0) - 12
    scale = usable_half_w / max(max_half_w, 1.0)

    cx = x + w / 2.0
    top_half_px = (top_w_in / 2.0) * scale
    bot_half_px = (bottom_w_in / 2.0) * scale

    # soil column (open excavation)
    c.setFillColor(colors.HexColor('#d6c9a8'))
    p = c.beginPath()
    p.moveTo(cx - top_half_px, grade_y)
    p.lineTo(cx + top_half_px, grade_y)
    p.lineTo(cx + bot_half_px, tank_y)
    p.lineTo(cx - bot_half_px, tank_y)
    p.close()
    c.drawPath(p, fill=1, stroke=0)

    # actual slope faces (solid lines — this is the real cut, not illustrative)
    c.setStrokeColor(colors.HexColor('#334155'))
    c.setLineWidth(1.1)
    c.line(cx - top_half_px, grade_y, cx - bot_half_px, tank_y)
    c.line(cx + top_half_px, grade_y, cx + bot_half_px, tank_y)

    # AquaCell band at the bottom of the excavation
    c.setFillColor(colors.HexColor('#cbd5e1'))
    c.setStrokeColor(NAVY)
    c.setLineWidth(0.85)
    c.rect(cx - bot_half_px, tank_y, bot_half_px * 2, 9, fill=1, stroke=1)
    c.setStrokeColor(colors.HexColor('#94a3b8'))
    c.setLineWidth(0.35)
    for i in range(1, 4):
        gx = cx - bot_half_px + (bot_half_px * 2 / 4.0) * i
        c.line(gx, tank_y, gx, tank_y + 9)

    # grade line + label
    c.setStrokeColor(colors.HexColor('#1e293b'))
    c.setLineWidth(1.0)
    c.line(x, grade_y, x + w, grade_y)
    c.setFillColor(colors.HexColor('#1e293b'))
    c.setFont(_F_BOLD, 5.5)
    c.drawString(x + 2, grade_y + 2, 'GRADE')

    # dimension labels
    c.setFillColor(NAVY)
    c.setFont(_F_BOLD, 6.5)
    c.drawCentredString(cx, grade_y + 18, f"{r['top_length_ft']:.1f} ft")
    c.drawCentredString(cx, tank_y - 16, f"{r['bottom_length_ft']:.1f} ft (tank)")
    c.setFillColor(GRAY)
    c.setFont(_F_REG, 5.5)
    c.drawRightString(x + w - 2, (grade_y + tank_y) / 2 + 8, f"{r['slope_ratio']}:1")
    c.drawRightString(x + w - 2, (grade_y + tank_y) / 2 - 2, f"{r['slope_angle_deg']}\u00b0")
    c.drawRightString(x + w - 2, (grade_y + tank_y) / 2 - 12, f"Depth {r['total_depth_ft']:.2f} ft")


_EXCAVATION_SLOPE_DISCLAIMER_TEXT = (
    "DISCLAIMER: Maximum allowable slopes shown are from OSHA 29 CFR 1926 Subpart P, Appendix B "
    "(Sloping and Benching), confirmed directly against osha.gov. These tabulated slopes apply only up "
    "to 20 ft of excavation depth -- excavations deeper than 20 ft require a registered professional "
    "engineer's design. Soil classification (assigning Type A/B/C) must be performed by a competent "
    "person per OSHA Appendix A visual and manual tests -- this tool does not classify soil, it only "
    "applies the tabulated slope once a type is selected. Excavation volume uses the prismoidal formula, "
    "which is mathematically exact for this uniform-slope rectangular shape, not an approximation. THE "
    "ENGINEER OF RECORD AND THE JOBSITE COMPETENT PERSON ARE SOLELY RESPONSIBLE FOR SOIL "
    "CLASSIFICATION, PROTECTIVE SYSTEM SELECTION, AND COMPLIANCE WITH ALL APPLICABLE OSHA AND LOCAL "
    "REQUIREMENTS."
)
_EXCAVATION_SLOPE_BOLD_TRIGGERS = ('THE ENGINEER OF RECORD AND THE JOBSITE',)


def build_excavation_slope_pdf(inputs, results, project_name=None):
    """Single-page submittal-ready PDF for the Excavation Slope calculator."""
    buffer = io.BytesIO()
    c = canvas.Canvas(buffer, pagesize=letter)
    generated_str = datetime.datetime.now().strftime('%m/%d/%Y %I:%M %p')

    band_h = 64
    c.setFillColor(NAVY)
    c.rect(0, PH - band_h, PW, band_h, fill=1, stroke=0)
    logo_path = os.path.join(app.static_folder, 'Wavin logo white.png')
    if logo_path and os.path.exists(logo_path):
        try:
            img = ImageReader(logo_path)
            c.drawImage(img, LM, PH - band_h + 8, width=160, height=46,
                        preserveAspectRatio=True, mask='auto')
        except Exception:
            pass
    c.setFillColor(WHITE)
    c.setFont(_F_HEAD, 14)
    c.drawRightString(PW - RM, PH - 24, 'AquaCell® Design Verification Dashboard')
    c.setFont(_F_REG, 9)
    c.setFillColor(colors.HexColor('#93c5fd'))
    c.drawRightString(PW - RM, PH - 37, 'Excavation Slope — OSHA 29 CFR 1926 Subpart P, Appendix B')
    c.setFont(_F_REG, 7)
    c.setFillColor(colors.HexColor('#94a3b8'))
    c.drawRightString(PW - RM, PH - 50, generated_str)

    y = PH - band_h - 10
    if project_name:
        c.setFillColor(GRAY)
        c.setFont(_F_BOLD, 9)
        c.drawString(LM, y, f'Project: {project_name}')
        y -= 16

    geom_rows = [
        ('Configuration',            'SC — Standard' if results['config'] == 'SC' else 'EX — Extra Strong'),
        ('Tank Footprint (bottom)',  f"{results['bottom_length_ft']} ft x {results['bottom_width_ft']} ft"),
        ('Tank Height',              f"{results['tank_height_ft']} ft"),
        ('Cover Depth',              f"{results['cover_ft']} ft"),
        ('Total Excavation Depth',   f"{results['total_depth_ft']} ft"),
        ('Soil Type',                results['soil_type_label']),
        ('Slope Ratio (H:V)',        f"{results['slope_ratio']}:1"),
        ('Slope Angle',              f"{results['slope_angle_deg']}\u00b0"),
    ]
    y = _draw_section_kv(c, y, 'EXCAVATION GEOMETRY', geom_rows, ncols=2)

    result_rows = [
        ('Offset per Side',          f"{results['offset_per_side_ft']} ft"),
        ('Top Footprint (at grade)', f"{results['top_length_ft']} ft x {results['top_width_ft']} ft"),
        ('Bottom Area',              f"{results['a_bottom_sf']:,.1f} sf"),
        ('Mid-Depth Area',           f"{results['a_mid_sf']:,.1f} sf"),
        ('Top Area',                 f"{results['a_top_sf']:,.1f} sf"),
        ('Excavation Volume',        f"{results['volume_cf']:,.1f} cf ({results['volume_cy']:,.2f} cy)"),
    ]
    y = _draw_section_kv(c, y, 'RESULTS', result_rows, ncols=2)

    warnings = results.get('warnings') or []
    if warnings:
        bar_h = 16
        c.setFillColor(AMBER)
        c.rect(LM, y - bar_h, CW, bar_h, fill=1, stroke=0)
        c.setFillColor(WHITE)
        c.setFont(_F_HEAD, 9)
        c.drawString(LM + 8, y - bar_h + 4, 'OSHA FLAGS')
        warn_top = y - bar_h
        line_h = 11
        pad = 8
        from reportlab.pdfbase.pdfmetrics import stringWidth
        max_w = CW - pad * 2
        wrapped = []
        for w_text in warnings:
            words = w_text.split()
            cur = ''
            for wd in words:
                test = (cur + ' ' + wd).strip()
                if stringWidth(test, _F_REG, 7.5) <= max_w:
                    cur = test
                else:
                    if cur:
                        wrapped.append(cur)
                    cur = wd
            if cur:
                wrapped.append(cur)
        warn_h = len(wrapped) * line_h + pad * 2
        warn_bottom = warn_top - warn_h
        c.setFillColor(LTAMB)
        c.setStrokeColor(AMBER)
        c.setLineWidth(0.6)
        c.rect(LM, warn_bottom, CW, warn_h, fill=1, stroke=1)
        ty = warn_top - pad - 6
        c.setFont(_F_REG, 7.5)
        c.setFillColor(BLACK)
        for line in wrapped:
            c.drawString(LM + pad, ty, line)
            ty -= line_h
        y = warn_bottom - 10

    disc_h = _disclaimer_box_height(_EXCAVATION_SLOPE_DISCLAIMER_TEXT)
    disc_top = 40 + disc_h
    available = y - disc_top - 10
    if available >= 90:
        diagram_h = min(available - 16, 170)
        bar_h = 16
        c.setFillColor(BLUE)
        c.rect(LM, y - bar_h, CW, bar_h, fill=1, stroke=0)
        c.setFillColor(WHITE)
        c.setFont(_F_HEAD, 9)
        c.drawString(LM + 8, y - bar_h + 4, 'CROSS-SECTION (NOT TO SCALE)')
        diagram_top = y - bar_h
        diagram_bottom = diagram_top - diagram_h
        c.setFillColor(LGRAY)
        c.setStrokeColor(MGRAY)
        c.setLineWidth(0.5)
        c.rect(LM, diagram_bottom, CW, diagram_h, fill=1, stroke=1)
        diagram_w = 240
        diagram_x = LM + (CW - diagram_w) / 2.0
        _draw_excavation_slope_diagram_pdf(c, diagram_x, diagram_top - 6, diagram_w, diagram_h - 10, results)
        y = diagram_bottom - 10

    _draw_disclaimer_block(c, 40, disclaimer_lines_raw=_EXCAVATION_SLOPE_DISCLAIMER_TEXT,
                            bold_triggers=_EXCAVATION_SLOPE_BOLD_TRIGGERS)

    c.showPage()
    c.save()
    buffer.seek(0)
    return buffer


def _draw_stepped_backfill_diagram_pdf(c, x, y_top, w, h, r):
    """
    ReportLab canvas diagram for the stepped backfill cross-section:
    an actual staircase profile (solid lines — the real cut, not a
    stress cone), widening step by step from the tank at the bottom
    to the outer footprint at grade.
    """
    top_margin = 24
    bottom_margin = 26
    usable_h = h - top_margin - bottom_margin
    grade_y = y_top - top_margin
    tank_y  = grade_y - usable_h

    total_depth = r['total_depth_ft']
    px_per_ft = usable_h / total_depth if total_depth > 0 else 1.0

    top_w_in    = r['outer_length_ft']
    bottom_w_in = r['bottom_length_ft']
    max_half = max(top_w_in, bottom_w_in) / 2.0
    usable_half_w = (w / 2.0) - 12
    scale = usable_half_w / max(max_half, 1.0)

    cx = x + w / 2.0

    # Build the staircase outline (right side only; left side is a mirror).
    # z is measured from the tank (0) up to grade (total_depth). ReportLab's
    # y-axis increases UPWARD (origin bottom-left), so as z increases toward
    # grade, y must increase toward grade_y — i.e. ADD, not subtract.
    z = 0.0
    pts_right = [(cx + (r['bottom_length_ft'] / 2.0) * scale, tank_y)]
    for idx, row in enumerate(r['step_rows']):
        h_k = row['riser_height_ft']
        o_end = row['offset_end_ft']
        z += h_k
        y_after = tank_y + z * px_per_ft
        x_after = cx + (r['bottom_length_ft'] / 2.0 + o_end) * scale
        pts_right.append((x_after, y_after))
        # vertical jump for the flat bench (skipped on the last/topmost riser,
        # which reaches grade directly with no bench above it)
        if idx < len(r['step_rows']) - 1:
            bench_w = r['bench_width_ft']
            x_bench_end = cx + (r['bottom_length_ft'] / 2.0 + o_end + bench_w) * scale
            pts_right.append((x_bench_end, y_after))

    # soil fill (polygon: right staircase up, across grade, left staircase down, close at tank)
    pts_left = [(2 * cx - px, py) for (px, py) in pts_right]
    poly_pts = pts_right + list(reversed(pts_left))

    c.setFillColor(colors.HexColor('#d6c9a8'))
    p = c.beginPath()
    p.moveTo(poly_pts[0][0], poly_pts[0][1])
    for px, py in poly_pts[1:]:
        p.lineTo(px, py)
    p.close()
    c.drawPath(p, fill=1, stroke=0)

    # staircase outline (solid — actual cut)
    c.setStrokeColor(colors.HexColor('#334155'))
    c.setLineWidth(1.0)
    for side_pts in (pts_right, pts_left):
        pth = c.beginPath()
        pth.moveTo(side_pts[0][0], side_pts[0][1])
        for px, py in side_pts[1:]:
            pth.lineTo(px, py)
        c.drawPath(pth, fill=0, stroke=1)

    # AquaCell band at the bottom
    bottom_half_px = (r['bottom_length_ft'] / 2.0) * scale
    c.setFillColor(colors.HexColor('#cbd5e1'))
    c.setStrokeColor(NAVY)
    c.setLineWidth(0.85)
    c.rect(cx - bottom_half_px, tank_y, bottom_half_px * 2, 8, fill=1, stroke=1)

    # grade line + label
    c.setStrokeColor(colors.HexColor('#1e293b'))
    c.setLineWidth(1.0)
    c.line(x, grade_y, x + w, grade_y)
    c.setFillColor(colors.HexColor('#1e293b'))
    c.setFont(_F_BOLD, 5.5)
    c.drawString(x + 2, grade_y + 2, 'GRADE')

    # dimension labels
    c.setFillColor(NAVY)
    c.setFont(_F_BOLD, 6.5)
    c.drawCentredString(cx, grade_y + 16, f"{r['outer_length_ft']:.1f} ft")
    c.drawCentredString(cx, tank_y - 16, f"{r['bottom_length_ft']:.1f} ft (tank)")
    c.setFillColor(GRAY)
    c.setFont(_F_REG, 5.5)
    c.drawRightString(x + w - 2, (grade_y + tank_y) / 2 + 6, f"{r['n_steps']} steps")
    c.drawRightString(x + w - 2, (grade_y + tank_y) / 2 - 4, f"Depth {r['total_depth_ft']:.2f} ft")


_STEPPED_BACKFILL_DISCLAIMER_TEXT = (
    "DISCLAIMER: This is a first-principles geometric calculation, not a Wavin-verified source. It "
    "replaces a simplified two-box-difference method with an exact calculation of the actual "
    "stepped/benched excavated void: each step is a sloped riser topped by a flat bench, with the "
    "topmost riser reaching grade directly (no bench above ground level). Volume uses the prismoidal "
    "formula per riser, which is mathematically exact for this shape, independently verified against "
    "brute-force numerical integration. Benching is NOT permitted in Type C soil per OSHA Appendix B. "
    "OSHA Table B-1 sets specific maximum bench height/width limits for Type A and Type B soil -- this "
    "tool does not enforce those specific tabulated dimensions; verify your chosen step height and bench "
    "width against Table B-1 yourself. THE ENGINEER OF RECORD AND THE JOBSITE COMPETENT PERSON ARE "
    "SOLELY RESPONSIBLE FOR SOIL CLASSIFICATION, PROTECTIVE SYSTEM SELECTION, AND COMPLIANCE WITH ALL "
    "APPLICABLE OSHA AND LOCAL REQUIREMENTS."
)
_STEPPED_BACKFILL_BOLD_TRIGGERS = ('THE ENGINEER OF RECORD AND THE JOBSITE',)


def build_stepped_backfill_pdf(inputs, results, project_name=None):
    """Single-page submittal-ready PDF for the Stepped Perimeter Backfill calculator."""
    buffer = io.BytesIO()
    c = canvas.Canvas(buffer, pagesize=letter)
    generated_str = datetime.datetime.now().strftime('%m/%d/%Y %I:%M %p')

    band_h = 64
    c.setFillColor(NAVY)
    c.rect(0, PH - band_h, PW, band_h, fill=1, stroke=0)
    logo_path = os.path.join(app.static_folder, 'Wavin logo white.png')
    if logo_path and os.path.exists(logo_path):
        try:
            img = ImageReader(logo_path)
            c.drawImage(img, LM, PH - band_h + 8, width=160, height=46,
                        preserveAspectRatio=True, mask='auto')
        except Exception:
            pass
    c.setFillColor(WHITE)
    c.setFont(_F_HEAD, 14)
    c.drawRightString(PW - RM, PH - 24, 'AquaCell® Design Verification Dashboard')
    c.setFont(_F_REG, 9)
    c.setFillColor(colors.HexColor('#93c5fd'))
    c.drawRightString(PW - RM, PH - 37, 'Stepped Perimeter Backfill \u2014 First-Principles Geometry')
    c.setFont(_F_REG, 7)
    c.setFillColor(colors.HexColor('#94a3b8'))
    c.drawRightString(PW - RM, PH - 50, generated_str)

    y = PH - band_h - 10
    if project_name:
        c.setFillColor(GRAY)
        c.setFont(_F_BOLD, 9)
        c.drawString(LM, y, f'Project: {project_name}')
        y -= 16

    geom_rows = [
        ('Configuration',            'SC — Standard' if results['config'] == 'SC' else 'EX — Extra Strong'),
        ('Tank Footprint (bottom)',  f"{results['bottom_length_ft']} ft x {results['bottom_width_ft']} ft"),
        ('Tank Height',              f"{results['tank_height_ft']} ft"),
        ('Cover Depth',              f"{results['cover_ft']} ft"),
        ('Total Excavation Depth',   f"{results['total_depth_ft']} ft"),
        ('Soil Type',                results['soil_type_label']),
        ('Slope Ratio (H:V)',        f"{results['slope_ratio']}:1"),
        ('Step Height / Bench Width', f"{results['step_height_ft']} ft / {results['bench_width_ft']} ft"),
    ]
    y = _draw_section_kv(c, y, 'BENCHING GEOMETRY', geom_rows, ncols=2)

    result_rows = [
        ('Number of Steps',            str(results['n_steps'])),
        ('Total Offset at Grade',      f"{results['total_offset_at_grade_ft']} ft"),
        ('Outer Footprint (at grade)', f"{results['outer_length_ft']} ft x {results['outer_width_ft']} ft"),
        ('Backfill Volume',            f"{results['volume_cf']:,.1f} cf ({results['volume_cy']:,.2f} cy)"),
    ]
    y = _draw_section_kv(c, y, 'RESULTS', result_rows, ncols=2)

    warnings = results.get('warnings') or []
    if warnings:
        bar_h = 16
        c.setFillColor(AMBER)
        c.rect(LM, y - bar_h, CW, bar_h, fill=1, stroke=0)
        c.setFillColor(WHITE)
        c.setFont(_F_HEAD, 9)
        c.drawString(LM + 8, y - bar_h + 4, 'OSHA FLAGS')
        warn_top = y - bar_h
        line_h = 11
        pad = 8
        from reportlab.pdfbase.pdfmetrics import stringWidth
        max_w = CW - pad * 2
        wrapped = []
        for w_text in warnings:
            words = w_text.split()
            cur = ''
            for wd in words:
                test = (cur + ' ' + wd).strip()
                if stringWidth(test, _F_REG, 7.5) <= max_w:
                    cur = test
                else:
                    if cur:
                        wrapped.append(cur)
                    cur = wd
            if cur:
                wrapped.append(cur)
        warn_h = len(wrapped) * line_h + pad * 2
        warn_bottom = warn_top - warn_h
        c.setFillColor(LTAMB)
        c.setStrokeColor(AMBER)
        c.setLineWidth(0.6)
        c.rect(LM, warn_bottom, CW, warn_h, fill=1, stroke=1)
        ty = warn_top - pad - 6
        c.setFont(_F_REG, 7.5)
        c.setFillColor(BLACK)
        for line in wrapped:
            c.drawString(LM + pad, ty, line)
            ty -= line_h
        y = warn_bottom - 10

    disc_h = _disclaimer_box_height(_STEPPED_BACKFILL_DISCLAIMER_TEXT)
    disc_top = 40 + disc_h
    available = y - disc_top - 10
    if available >= 90:
        diagram_h = min(available - 16, 170)
        bar_h = 16
        c.setFillColor(BLUE)
        c.rect(LM, y - bar_h, CW, bar_h, fill=1, stroke=0)
        c.setFillColor(WHITE)
        c.setFont(_F_HEAD, 9)
        c.drawString(LM + 8, y - bar_h + 4, 'CROSS-SECTION (NOT TO SCALE)')
        diagram_top = y - bar_h
        diagram_bottom = diagram_top - diagram_h
        c.setFillColor(LGRAY)
        c.setStrokeColor(MGRAY)
        c.setLineWidth(0.5)
        c.rect(LM, diagram_bottom, CW, diagram_h, fill=1, stroke=1)
        diagram_w = 240
        diagram_x = LM + (CW - diagram_w) / 2.0
        _draw_stepped_backfill_diagram_pdf(c, diagram_x, diagram_top - 6, diagram_w, diagram_h - 10, results)
        y = diagram_bottom - 10

    _draw_disclaimer_block(c, 40, disclaimer_lines_raw=_STEPPED_BACKFILL_DISCLAIMER_TEXT,
                            bold_triggers=_STEPPED_BACKFILL_BOLD_TRIGGERS)

    c.showPage()
    c.save()
    buffer.seek(0)
    return buffer


def _draw_min_cover_gauge_pdf(c, x, y_top, w, h, r):
    """
    ReportLab canvas "compliance gauge" for min/max cover: a horizontal
    bar spanning [min required -> max allowed], with the proposed cover
    plotted as a marker. Deliberately NOT drawn to a linear physical
    scale (min and max can differ by 10x+), so the diagram stays legible
    regardless of how far apart the two figures are.
    """
    min_ft  = r['min_cover_ft']
    max_ft  = r['max_cover_ft']
    cover_ft = r['cover_ft']

    bar_y = y_top - h / 2.0
    bar_left = x + 20
    bar_right = x + w - 20
    bar_w = bar_right - bar_left

    span = max(max_ft - min_ft, 0.01)

    def pos_of(v):
        frac = (v - min_ft) / span
        frac = max(-0.15, min(1.15, frac))
        return bar_left + frac * bar_w

    # bar background (the "safe" window)
    c.setFillColor(LTGRN if r['min_status'] == 'PASS' and r['max_status'] == 'PASS' else colors.HexColor('#fef3c7'))
    c.setStrokeColor(MGRAY)
    c.setLineWidth(0.75)
    c.rect(bar_left, bar_y - 8, bar_w, 16, fill=1, stroke=1)

    # min / max end ticks + labels
    c.setStrokeColor(colors.HexColor('#334155'))
    c.setLineWidth(1.25)
    c.line(bar_left, bar_y - 14, bar_left, bar_y + 14)
    c.line(bar_right, bar_y - 14, bar_right, bar_y + 14)

    c.setFillColor(colors.HexColor('#334155'))
    c.setFont(_F_BOLD, 7)
    c.drawCentredString(bar_left, bar_y - 22, f"Min {min_ft:.2f} ft")
    label = f"Max {max_ft:.1f} ft"
    if r['layers'] > 1:
        label += " *"
    c.drawCentredString(bar_right, bar_y - 22, label)

    # proposed-cover marker
    mx = pos_of(cover_ft)
    marker_color = RED if (r['min_status'] == 'FAIL' or r['max_status'] == 'FAIL') else colors.HexColor('#1d4ed8')
    c.setFillColor(marker_color)
    c.setStrokeColor(marker_color)
    c.setLineWidth(2)
    c.line(mx, bar_y - 20, mx, bar_y + 20)
    tri = c.beginPath()
    tri.moveTo(mx - 5, bar_y + 20)
    tri.lineTo(mx + 5, bar_y + 20)
    tri.lineTo(mx, bar_y + 27)
    tri.close()
    c.drawPath(tri, fill=1, stroke=0)
    c.setFont(_F_BOLD, 8)
    c.drawCentredString(mx, bar_y + 34, f"Proposed: {cover_ft:.2f} ft")

    if r['layers'] > 1:
        c.setFillColor(GRAY)
        c.setFont(_F_REG, 6.5)
        c.drawCentredString(x + w / 2.0, y_top - h + 4, "* single-layer figure \u2014 not Wavin-verified for multi-layer tanks")


_MIN_COVER_BURIAL_DISCLAIMER_TEXT = (
    "DISCLAIMER: Minimum and maximum cover depths shown are from Wavin drawing AQ-100-08, Rev 2 "
    "(4/1/2026), \"AquaCell Cover & Burial Depths - Standard & EX Models,\" read directly from the "
    "drawing. Minimum cover applies regardless of layer count. Maximum cover is explicitly stated on "
    "the drawing as applying to a SINGLE-LAYER tank; for multi-layer tanks Wavin states the window of "
    "application may be limited without giving an exact reduced figure. THE ENGINEER OF RECORD IS "
    "SOLELY RESPONSIBLE FOR VERIFYING FINAL COVER DEPTH AND CONSULTING WAVIN DIRECTLY FOR ANY "
    "MULTI-LAYER TANK CONFIGURATION."
)
_MIN_COVER_BURIAL_BOLD_TRIGGERS = ('THE ENGINEER OF RECORD',)


def build_min_cover_burial_pdf(inputs, results, project_name=None):
    """Single-page submittal-ready PDF for the Min Cover / Burial Depth calculator."""
    buffer = io.BytesIO()
    c = canvas.Canvas(buffer, pagesize=letter)
    generated_str = datetime.datetime.now().strftime('%m/%d/%Y %I:%M %p')

    band_h = 64
    c.setFillColor(NAVY)
    c.rect(0, PH - band_h, PW, band_h, fill=1, stroke=0)
    logo_path = os.path.join(app.static_folder, 'Wavin logo white.png')
    if logo_path and os.path.exists(logo_path):
        try:
            img = ImageReader(logo_path)
            c.drawImage(img, LM, PH - band_h + 8, width=160, height=46,
                        preserveAspectRatio=True, mask='auto')
        except Exception:
            pass
    c.setFillColor(WHITE)
    c.setFont(_F_HEAD, 14)
    c.drawRightString(PW - RM, PH - 24, 'AquaCell® Design Verification Dashboard')
    c.setFont(_F_REG, 9)
    c.setFillColor(colors.HexColor('#93c5fd'))
    c.drawRightString(PW - RM, PH - 37, 'Min Cover / Burial Depth \u2014 Wavin AQ-100-08, Rev 2')
    c.setFont(_F_REG, 7)
    c.setFillColor(colors.HexColor('#94a3b8'))
    c.drawRightString(PW - RM, PH - 50, generated_str)

    y = PH - band_h - 10
    if project_name:
        c.setFillColor(GRAY)
        c.setFont(_F_BOLD, 9)
        c.drawString(LM, y, f'Project: {project_name}')
        y -= 16

    geom_rows = [
        ('Configuration',        'SC — Standard' if results['config'] == 'SC' else 'EX — Extra Strong'),
        ('Traffic Load',         results['traffic_load']),
        ('Layers',               str(results['layers'])),
        ('Tank Height',          f"{results['tank_height_ft']} ft"),
        ('Proposed Cover Depth', f"{results['cover_ft']} ft"),
        ('Total Excavation Depth', f"{results['total_depth_ft']} ft"),
    ]
    y = _draw_section_kv(c, y, 'TANK GEOMETRY', geom_rows, ncols=2)

    result_rows = [
        ('Min. Required Cover',  f"{results['min_cover_ft']:.2f} ft ({results['min_cover_in']:.0f} in)"),
        ('Min. Cover Status',    results['min_status']),
        ('Max. Allowed Cover (single-layer)', f"{results['max_cover_ft']} ft"),
        ('Max. Cover Status',    results['max_status_label']),
    ]
    y = _draw_section_kv(c, y, 'RESULTS', result_rows, ncols=2)

    warnings = results.get('warnings') or []
    if warnings:
        bar_h = 16
        c.setFillColor(AMBER)
        c.rect(LM, y - bar_h, CW, bar_h, fill=1, stroke=0)
        c.setFillColor(WHITE)
        c.setFont(_F_HEAD, 9)
        c.drawString(LM + 8, y - bar_h + 4, 'FLAGS')
        warn_top = y - bar_h
        line_h = 11
        pad = 8
        from reportlab.pdfbase.pdfmetrics import stringWidth
        max_w = CW - pad * 2
        wrapped = []
        for w_text in warnings:
            words = w_text.split()
            cur = ''
            for wd in words:
                test = (cur + ' ' + wd).strip()
                if stringWidth(test, _F_REG, 7.5) <= max_w:
                    cur = test
                else:
                    if cur:
                        wrapped.append(cur)
                    cur = wd
            if cur:
                wrapped.append(cur)
        warn_h = len(wrapped) * line_h + pad * 2
        warn_bottom = warn_top - warn_h
        c.setFillColor(LTAMB)
        c.setStrokeColor(AMBER)
        c.setLineWidth(0.6)
        c.rect(LM, warn_bottom, CW, warn_h, fill=1, stroke=1)
        ty = warn_top - pad - 6
        c.setFont(_F_REG, 7.5)
        c.setFillColor(BLACK)
        for line in wrapped:
            c.drawString(LM + pad, ty, line)
            ty -= line_h
        y = warn_bottom - 10

    disc_h = _disclaimer_box_height(_MIN_COVER_BURIAL_DISCLAIMER_TEXT)
    disc_top = 40 + disc_h
    available = y - disc_top - 10
    if available >= 90:
        diagram_h = min(available - 16, 150)
        bar_h = 16
        c.setFillColor(BLUE)
        c.rect(LM, y - bar_h, CW, bar_h, fill=1, stroke=0)
        c.setFillColor(WHITE)
        c.setFont(_F_HEAD, 9)
        c.drawString(LM + 8, y - bar_h + 4, 'COMPLIANCE GAUGE (NOT TO SCALE)')
        diagram_top = y - bar_h
        diagram_bottom = diagram_top - diagram_h
        c.setFillColor(LGRAY)
        c.setStrokeColor(MGRAY)
        c.setLineWidth(0.5)
        c.rect(LM, diagram_bottom, CW, diagram_h, fill=1, stroke=1)
        _draw_min_cover_gauge_pdf(c, LM, diagram_top - 6, CW, diagram_h - 10, results)
        y = diagram_bottom - 10

    _draw_disclaimer_block(c, 40, disclaimer_lines_raw=_MIN_COVER_BURIAL_DISCLAIMER_TEXT,
                            bold_triggers=_MIN_COVER_BURIAL_BOLD_TRIGGERS)

    c.showPage()
    c.save()
    buffer.seek(0)
    return buffer


_MIN_DIST_STRUCT_DISCLAIMER_TEXT = (
    "DISCLAIMER: This setback is a preliminary geometric screen based on a single soil "
    "load-influence wedge projected from the adjacent foundation base at the entered internal "
    "shear angle. It is NOT a geotechnical or structural design and does not account for surcharge "
    "loads, groundwater, sloped grade, layered or cohesive soils, wall/footing eccentricity, or "
    "global stability. The Engineer of Record and, where warranted, a licensed geotechnical "
    "engineer are solely responsible for confirming the actual angle of influence, soil parameters, "
    "and site conditions. FINAL SETBACKS, SHORING, AND LOAD-TRANSFER DETAILS MUST BE CONFIRMED BY "
    "A LICENSED PROFESSIONAL ENGINEER using project-specific plans and soils data."
)
_MIN_DIST_STRUCT_BOLD_TRIGGERS = ('FINAL SETBACKS', 'LICENSED PROFESSIONAL', 'NOT a geotechnical')


def _draw_min_dist_struct_diagram_pdf(c, x0, y0, w_area, h_area, r):
    """Scaled cross-section: finish grade line, adjacent foundation to depth
    H1, tank base to depth H2, and the wedge line rising from the tank base
    at angle 'a' to grade. The horizontal run to grade = L_min. Feet-honest
    within the drawable box."""
    h1 = r['h1_found_depth_ft']
    h2 = r['h2_tank_depth_ft']
    l_min = r['l_min_ft']
    angle = r['shear_angle_deg']

    # Model space (feet): x from 0 (foundation face) rightward; y downward = depth.
    # Show a little structure width to the left and a little tank width to the right.
    struct_w = max(h2 * 0.35, 2.0)
    tank_w = max(l_min * 0.9, h2 * 0.6, 3.0)
    total_w_ft = struct_w + max(l_min, 0.001) + tank_w
    total_h_ft = max(h2 * 1.25, 1.0)

    pad = 16
    draw_w = w_area - pad * 2
    draw_h = h_area - pad * 2
    if total_w_ft <= 0 or total_h_ft <= 0:
        return
    s = min(draw_w / total_w_ft, draw_h / total_h_ft)   # ft -> pt

    # Origin: foundation face at model x=struct_w; grade at top of drawable area.
    ox = x0 + pad
    grade_y = y0 + h_area - pad
    def X(ft): return ox + ft * s
    def Y(depth_ft): return grade_y - depth_ft * s   # depth grows downward

    found_face_x = struct_w  # model-x of the foundation right face / tank-side

    # Finish grade line
    c.setStrokeColor(GRAY); c.setLineWidth(0.8); c.setDash()
    c.line(X(0), grade_y, X(total_w_ft), grade_y)
    c.setFillColor(GRAY); c.setFont(_F_REG, 6.5)
    c.drawString(X(0), grade_y + 3, 'FINISH GRADE')

    # Adjacent structure (foundation) block
    c.setFillColor(MGRAY); c.setStrokeColor(GRAY); c.setLineWidth(0.7)
    c.rect(X(0), Y(h1), (found_face_x) * s, h1 * s, fill=1, stroke=1)
    c.setFillColor(BLACK); c.setFont(_F_BOLD, 6.5)
    c.drawCentredString(X(found_face_x / 2.0), Y(h1 / 2.0), 'STRUCTURE')
    c.setFont(_F_REG, 6)
    c.drawCentredString(X(found_face_x / 2.0), Y(h1 / 2.0) - 8, f'H1 = {h1:.2f} ft')

    # Tank block (starts at required setback from foundation face)
    tank_left = found_face_x + max(l_min, 0.0)
    c.setFillColor(LTBLUE); c.setStrokeColor(BLUE); c.setLineWidth(0.9)
    c.rect(X(tank_left), Y(h2), tank_w * s, (h2 - 0.0) * s, fill=1, stroke=1)
    c.setFillColor(DKBLUE); c.setFont(_F_BOLD, 6.5)
    c.drawCentredString(X(tank_left + tank_w / 2.0), Y(h2 * 0.5), 'AquaCell')
    c.setFillColor(BLACK); c.setFont(_F_REG, 6)
    c.drawCentredString(X(tank_left + tank_w / 2.0), Y(h2 * 0.5) - 8, f'H2 = {h2:.2f} ft')

    # Wedge line: from tank base (tank_left, h2) up to grade at angle 'a'.
    # Horizontal run to grade = l_min, landing at model-x = found_face_x.
    c.setStrokeColor(RED); c.setLineWidth(1.3); c.setDash(3, 2)
    c.line(X(tank_left), Y(h2), X(found_face_x), Y(0))
    c.setDash()
    c.setFillColor(RED); c.setFont(_F_OBL, 6)
    c.drawString(X((tank_left + found_face_x) / 2.0) + 2,
                 Y(h2 / 2.0) + 2, f'wedge {angle:.0f}\u00b0')

    # L_min dimension arrow along grade between foundation face and tank face
    dim_y = grade_y - 10
    c.setStrokeColor(DKBLUE); c.setLineWidth(0.8)
    c.line(X(found_face_x), dim_y, X(tank_left), dim_y)
    for xx in (found_face_x, tank_left):
        c.line(X(xx), dim_y - 3, X(xx), dim_y + 3)
    c.setFillColor(DKBLUE); c.setFont(_F_BOLD, 7)
    c.drawCentredString(X((found_face_x + tank_left) / 2.0), dim_y - 10,
                        f'L min = {l_min:.2f} ft')


def build_min_dist_struct_pdf(inputs, results, project_name=None):
    """Single-page submittal-ready PDF for the Min Distance from Structure
    (building / footing / retaining-wall setback) calculator."""
    buffer = io.BytesIO()
    c = canvas.Canvas(buffer, pagesize=letter)
    generated_str = datetime.datetime.now().strftime('%m/%d/%Y %I:%M %p')

    band_h = 64
    c.setFillColor(NAVY)
    c.rect(0, PH - band_h, PW, band_h, fill=1, stroke=0)
    logo_path = os.path.join(app.static_folder, 'Wavin logo white.png')
    if logo_path and os.path.exists(logo_path):
        try:
            img = ImageReader(logo_path)
            c.drawImage(img, LM, PH - band_h + 8, width=160, height=46,
                        preserveAspectRatio=True, mask='auto')
        except Exception:
            pass
    c.setFillColor(WHITE)
    c.setFont(_F_HEAD, 14)
    c.drawRightString(PW - RM, PH - 24, 'AquaCell® Design Verification Dashboard')
    c.setFont(_F_REG, 9)
    c.setFillColor(colors.HexColor('#93c5fd'))
    c.drawRightString(PW - RM, PH - 37, 'Min Distance from Structure \u2014 Foundation Setback')
    c.setFont(_F_REG, 7)
    c.setFillColor(colors.HexColor('#94a3b8'))
    c.drawRightString(PW - RM, PH - 50, generated_str)

    y = PH - band_h - 10
    if project_name:
        c.setFillColor(GRAY)
        c.setFont(_F_BOLD, 9)
        c.drawString(LM, y, f'Project: {project_name}')
        y -= 16

    # Hero: required setback + PASS/FAIL if a proposed distance was given
    status = results.get('status')
    hero_status = status if status in ('PASS', 'FAIL') else 'NA'
    hero_val = f"{results['l_min_ft']:.2f} ft"
    if results['wedge_clears']:
        sub = 'No setback required \u2014 tank base at/above foundation base'
    else:
        sub = f"Minimum horizontal setback ({results['l_min_in']:.0f} in) from structure to tank"
    y = _draw_fos_hero(c, y, hero_val, sub, hero_status)

    in_rows = [
        ('Foundation Depth (H1)', f"{results['h1_found_depth_ft']:.2f} ft"),
        ('Tank Base Depth (H2)',  f"{results['h2_tank_depth_ft']:.2f} ft"),
        ('Internal Shear Angle (a)', f"{results['shear_angle_deg']:.1f}\u00b0"),
        ('Depth Difference (H2\u2212H1)', f"{results['depth_diff_ft']:.2f} ft"),
    ]
    y = _draw_section_kv(c, y, 'INPUTS', in_rows, ncols=2)

    res_rows = [('Required Min. Setback (L min)',
                 f"{results['l_min_ft']:.2f} ft ({results['l_min_in']:.0f} in)")]
    if results.get('proposed_distance_ft') is not None:
        res_rows.append(('Proposed Distance', f"{results['proposed_distance_ft']:.2f} ft"))
        res_rows.append(('Margin (Proposed \u2212 Required)', f"{results['margin_ft']:.2f} ft"))
        res_rows.append(('Setback Check', status or 'NA'))
    y = _draw_section_kv(c, y, 'RESULTS', res_rows, ncols=2)

    # Formula line
    c.setFillColor(GRAY); c.setFont(_F_OBL, 7.5)
    c.drawString(LM, y - 2, 'Method: L min = (H2 \u2212 H1) \u00d7 tan(90\u00b0 \u2212 a) = (H2 \u2212 H1) \u00f7 tan(a). '
                 'Internal Wavin method (no standalone drawing number).')
    y -= 16

    # Notes / flags
    notes = results.get('notes') or []
    if notes:
        bar_h = 16
        c.setFillColor(AMBER)
        c.rect(LM, y - bar_h, CW, bar_h, fill=1, stroke=0)
        c.setFillColor(WHITE); c.setFont(_F_HEAD, 9)
        c.drawString(LM + 8, y - bar_h + 4, 'NOTES / FLAGS')
        warn_top = y - bar_h
        line_h = 11; pad = 8
        from reportlab.pdfbase.pdfmetrics import stringWidth
        max_w = CW - pad * 2
        wrapped = []
        for w_text in notes:
            words = w_text.split(); cur = ''
            for wd in words:
                test = (cur + ' ' + wd).strip()
                if stringWidth(test, _F_REG, 7.5) <= max_w:
                    cur = test
                else:
                    if cur:
                        wrapped.append(cur)
                    cur = wd
            if cur:
                wrapped.append(cur)
        warn_h = len(wrapped) * line_h + pad * 2
        warn_bottom = warn_top - warn_h
        c.setFillColor(LTAMB); c.setStrokeColor(AMBER); c.setLineWidth(0.6)
        c.rect(LM, warn_bottom, CW, warn_h, fill=1, stroke=1)
        ty = warn_top - pad - 6
        c.setFont(_F_REG, 7.5); c.setFillColor(BLACK)
        for line in wrapped:
            c.drawString(LM + pad, ty, line)
            ty -= line_h
        y = warn_bottom - 10

    # Cross-section diagram (if room)
    disc_h = _disclaimer_box_height(_MIN_DIST_STRUCT_DISCLAIMER_TEXT)
    disc_top = 40 + disc_h
    available = y - disc_top - 10
    if available >= 90:
        diagram_h = min(available - 16, 175)
        bar_h = 16
        c.setFillColor(BLUE)
        c.rect(LM, y - bar_h, CW, bar_h, fill=1, stroke=0)
        c.setFillColor(WHITE); c.setFont(_F_HEAD, 9)
        c.drawString(LM + 8, y - bar_h + 4, 'CROSS-SECTION (NOT TO SCALE)')
        diagram_top = y - bar_h
        diagram_bottom = diagram_top - diagram_h
        c.setFillColor(LGRAY); c.setStrokeColor(MGRAY); c.setLineWidth(0.5)
        c.rect(LM, diagram_bottom, CW, diagram_h, fill=1, stroke=1)
        _draw_min_dist_struct_diagram_pdf(c, LM, diagram_bottom, CW, diagram_h, results)
        y = diagram_bottom - 10

    _draw_disclaimer_block(c, 40, disclaimer_lines_raw=_MIN_DIST_STRUCT_DISCLAIMER_TEXT,
                            bold_triggers=_MIN_DIST_STRUCT_BOLD_TRIGGERS)

    c.showPage()
    c.save()
    buffer.seek(0)
    return buffer


_COMPLEX_SHAPE_DISCLAIMER_TEXT = (
    "This conceptual schematic is a preliminary planning aid only and is NOT a stamped engineering "
    "design or a construction layout. Crate counts and footprint areas are approximate: envelope "
    "(fit-to-footprint) mode packs whole rectangular modules into the entered dimensions and does not "
    "account for stepped corners, angled edges, interior obstructions, or field trimming. The Engineer "
    "of Record and a project-specific takeoff (e.g. CAD / Bluebeam) remain the source of truth for final "
    "quantities. AquaCell module dimensions follow published product data. FINAL LAYOUTS, CAPACITIES, "
    "AND INSTALLATION DEPTHS MUST BE CONFIRMED BY A LICENSED PROFESSIONAL ENGINEER."
)
_COMPLEX_SHAPE_BOLD_TRIGGERS = ['NOT', 'source of truth', 'MUST BE CONFIRMED BY A LICENSED PROFESSIONAL ENGINEER']


def _draw_complex_shape_plan_pdf(c, x0, y0, w_area, h_area, results):
    """Draw the plan-view footprint from the row data, scaled to fit the
    given drawable box (x0,y0 = bottom-left; w_area,h_area = box size).
    Mirrors the on-screen SVG: shaded rows, crate grid, thick perimeter
    outline, dashed bounding box, and a scale bar. Feet-honest scaling."""
    MW = results['module_wid_ft']
    ML = results['module_len_ft']
    rows = results['rows']
    n_rows = len(rows)
    if n_rows == 0:
        return

    max_col = max(r['offset_crates'] + r['crate_count'] for r in rows)
    width_ft = max_col * MW
    length_ft = n_rows * ML

    # Reserve strip at bottom for scale bar.
    bar_strip = 26
    draw_h = h_area - bar_strip
    draw_w = w_area
    s = min(draw_w / width_ft, draw_h / length_ft)   # ft -> pt, uniform

    shape_w = width_ft * s
    shape_h = length_ft * s
    # center in the box
    ox = x0 + (w_area - shape_w) / 2.0
    oy = y0 + bar_strip + (draw_h - shape_h) / 2.0

    def px(col): return ox + col * MW * s
    def py_top(row): return oy + shape_h - row * ML * s   # row 0 at top

    # Dashed bounding box
    c.setStrokeColor(DKBLUE)
    c.setLineWidth(0.7)
    c.setDash(4, 3)
    c.rect(ox, oy, shape_w, shape_h, fill=0, stroke=1)
    c.setDash()

    # Row fills
    c.setFillColor(LTBLUE)
    for i, r in enumerate(rows):
        x = px(r['offset_crates'])
        yt = py_top(i)
        w = r['crate_count'] * MW * s
        h = ML * s
        c.rect(x, yt - h, w, h, fill=1, stroke=0)

    # Crate grid (light)
    c.setStrokeColor(MGRAY)
    c.setLineWidth(0.3)
    for i, r in enumerate(rows):
        yt = py_top(i)
        yb = yt - ML * s
        for cc in range(r['offset_crates'], r['offset_crates'] + r['crate_count'] + 1):
            gx = px(cc)
            c.line(gx, yb, gx, yt)
        c.line(px(r['offset_crates']), yb, px(r['offset_crates'] + r['crate_count']), yb)
        c.line(px(r['offset_crates']), yt, px(r['offset_crates'] + r['crate_count']), yt)

    # Perimeter outline (thick) — exposed boundary edges of the union
    filled = set()
    for i, r in enumerate(rows):
        for cc in range(r['offset_crates'], r['offset_crates'] + r['crate_count']):
            filled.add((i, cc))
    def has(rr, cc): return (rr, cc) in filled
    c.setStrokeColor(BLUE)
    c.setLineWidth(2)
    for i, r in enumerate(rows):
        yt = py_top(i)
        yb = yt - ML * s
        for cc in range(r['offset_crates'], r['offset_crates'] + r['crate_count']):
            xl = px(cc); xr = px(cc + 1)
            if not has(i - 1, cc): c.line(xl, yt, xr, yt)          # top
            if not has(i + 1, cc): c.line(xl, yb, xr, yb)          # bottom
            if not has(i, cc - 1): c.line(xl, yb, xl, yt)          # left
            if not has(i, cc + 1): c.line(xr, yb, xr, yt)          # right

    # Dimension labels
    c.setFillColor(GRAY)
    c.setFont(_F_REG, 7)
    c.drawCentredString(ox + shape_w / 2, oy + shape_h + 4,
                        f"{round(width_ft,2)} ft ({max_col} crates)")
    c.saveState()
    c.translate(ox - 6, oy + shape_h / 2)
    c.rotate(90)
    c.drawCentredString(0, 0, f"{round(length_ft,2)} ft ({n_rows} rows)")
    c.restoreState()

    # Scale bar: pick a round footage that fits
    candidates = [5, 10, 25, 50, 100, 200]
    bar_ft = candidates[0]
    for cand in candidates:
        if cand * s <= shape_w * 0.6:
            bar_ft = cand
    bar_px = bar_ft * s
    bx = x0 + 4
    by = y0 + 8
    c.setStrokeColor(BLACK)
    c.setLineWidth(1)
    c.setFillColor(BLACK)
    c.rect(bx, by, bar_px, 4, fill=1, stroke=0)
    c.setFont(_F_REG, 7)
    c.drawString(bx, by + 8, f"{bar_ft} ft")
    c.setFillColor(GRAY)
    c.drawRightString(x0 + w_area, by + 8,
                      f"1 crate = {round(ML,3)} ft x {round(MW,4)} ft")


def build_complex_shape_pdf(inputs, results, project_name=None):
    """Two-page conceptual submittal PDF for the Complex Shape Builder.
    Page 1: configuration + derived quantities. Page 2: scaled plan-view."""
    buffer = io.BytesIO()
    c = canvas.Canvas(buffer, pagesize=letter)
    generated_str = datetime.datetime.now().strftime('%m/%d/%Y %I:%M %p')

    def header(subtitle):
        band_h = 64
        c.setFillColor(NAVY)
        c.rect(0, PH - band_h, PW, band_h, fill=1, stroke=0)
        logo_path = os.path.join(app.static_folder, 'Wavin logo white.png')
        if logo_path and os.path.exists(logo_path):
            try:
                img = ImageReader(logo_path)
                c.drawImage(img, LM, PH - band_h + 8, width=160, height=46,
                            preserveAspectRatio=True, mask='auto')
            except Exception:
                pass
        c.setFillColor(WHITE)
        c.setFont(_F_HEAD, 14)
        c.drawRightString(PW - RM, PH - 24, 'AquaCell® Design Verification Dashboard')
        c.setFont(_F_REG, 9)
        c.setFillColor(colors.HexColor('#93c5fd'))
        c.drawRightString(PW - RM, PH - 37, subtitle)
        c.setFont(_F_REG, 7)
        c.setFillColor(colors.HexColor('#94a3b8'))
        c.drawRightString(PW - RM, PH - 50, generated_str)
        return PH - band_h - 10

    # ── PAGE 1 ──────────────────────────────────────────────────────
    y = header('Complex Shape Builder \u2014 Conceptual Schematic')
    if project_name:
        c.setFillColor(GRAY)
        c.setFont(_F_BOLD, 9)
        c.drawString(LM, y, f'Project: {project_name}')
        y -= 16

    mode = results.get('mode', 'rows')
    mode_label = 'Fit to Footprint (envelope)' if mode == 'envelope' else 'Build by Rows'
    cfg_rows = [
        ('Configuration', 'SC — Standard' if results['config'] == 'SC' else 'EX — Extra Strong'),
        ('Build Mode', mode_label),
        ('Number of Layers', str(results['layers'])),
        ('Tank Height', f"{results['tank_height_ft']} ft"),
        ('Number of Rows', str(results['n_rows'])),
        ('Total Crates / Layer', f"{results['total_crates_layer']:,}"),
    ]
    y = _draw_section_kv(c, y, 'SYSTEM CONFIGURATION', cfg_rows, ncols=2)

    if mode == 'envelope' and results.get('envelope'):
        e = results['envelope']
        orient_label = ('Long axis down length' if e['orientation'] == 'len_along_length'
                        else 'Long axis across width')
        env_rows = [
            ('Entered Footprint', f"{e['entered_width_ft']} ft x {e['entered_length_ft']} ft"),
            ('Used Footprint (snapped down)', f"{e['used_width_ft']} ft x {e['used_length_ft']} ft"),
            ('Crate Orientation', orient_label),
            ('Crates — long axis down length', f"{e['crates_len_along_length']:,}"),
            ('Crates — long axis across width', f"{e['crates_len_along_width']:,}"),
            ('Active Count', f"{results['total_crates_layer']:,} / layer"),
        ]
        y = _draw_section_kv(c, y, 'ENVELOPE / FOOTPRINT', env_rows, ncols=2)

    qty_rows = [
        ('Net Footprint Area', f"{results['net_footprint_area_sf']:,.2f} sf"),
        ('Bounding Box Area', f"{results['bounding_box_area_sf']:,.2f} sf"),
        ('Fill Efficiency', f"{results['fill_efficiency_pct']}%"),
        ('Perimeter', f"{results['perimeter_ft']:,.2f} ft"),
        ('Total Crates (all layers)', f"{results['total_crates_all_layers']:,}"),
        ('Bounding W x L', f"{results['bounding_width_ft']} x {results['bounding_length_ft']} ft"),
    ]
    y = _draw_section_kv(c, y, 'DERIVED QUANTITIES', qty_rows, ncols=2)

    _draw_disclaimer_block(c, 40, disclaimer_lines_raw=_COMPLEX_SHAPE_DISCLAIMER_TEXT,
                            bold_triggers=_COMPLEX_SHAPE_BOLD_TRIGGERS)
    c.showPage()

    # ── PAGE 2 ──────────────────────────────────────────────────────
    y = header('Conceptual Plan View (Top-Down)')
    c.setFillColor(GRAY)
    c.setFont(_F_BOLD, 10)
    title_bits = f"AquaCell {results['config']} | {results['bounding_width_ft']} x {results['bounding_length_ft']} ft | {results['total_crates_layer']:,} crates/layer"
    c.drawString(LM, y, title_bits)
    y -= 6

    bar_h = 16
    c.setFillColor(BLUE)
    c.rect(LM, y - bar_h, CW, bar_h, fill=1, stroke=0)
    c.setFillColor(WHITE)
    c.setFont(_F_HEAD, 9)
    c.drawString(LM + 8, y - bar_h + 4, 'PLAN VIEW \u2014 SHADED = CRATE MODULES, BLUE OUTLINE = PERIMETER')
    box_top = y - bar_h

    disc_h = _disclaimer_box_height(_COMPLEX_SHAPE_DISCLAIMER_TEXT)
    box_bottom = 40 + disc_h + 10
    box_h = box_top - box_bottom
    c.setFillColor(WHITE)
    c.setStrokeColor(MGRAY)
    c.setLineWidth(0.5)
    c.rect(LM, box_bottom, CW, box_h, fill=1, stroke=1)

    _draw_complex_shape_plan_pdf(c, LM + 10, box_bottom + 6, CW - 20, box_h - 12, results)

    _draw_disclaimer_block(c, 40, disclaimer_lines_raw=_COMPLEX_SHAPE_DISCLAIMER_TEXT,
                            bold_triggers=_COMPLEX_SHAPE_BOLD_TRIGGERS)
    c.showPage()
    c.save()
    buffer.seek(0)
    return buffer


# ══════════════════════════════════════════════════════════════════
#  CALC ENGINE  —  single-tank calculation (returns dict)
# ══════════════════════════════════════════════════════════════════
def calc_tank(t):
    """
    t: dict with keys matching the multi-tank form field names.
    Returns a results dict with all derived quantities.
    """
    config  = t.get('config', 'SC')
    layers  = int(t.get('layers', 3))
    cd      = CONFIG_DATA[config]

    surface_elev     = float(t.get('surface_elev', 0) or 0)
    tank_bottom_elev = float(t.get('tank_bottom_elev', 0) or 0)
    traffic_load     = t.get('traffic_load', 'HS20')
    known_width      = float(t.get('known_width', 0) or 0)
    known_length     = float(t.get('known_length', 0) or 0)
    perimeter_stone_width = float(t.get('perimeter_stone_width', 1.0) or 1.0)
    cover_stone      = float(t.get('cover_stone', 1.0) or 1.0)
    base_stone       = float(t.get('base_stone', 0.333) or 0.333)
    stone_void       = float(t.get('stone_void', 0.40) or 0.40)
    # 0% waste is valid — only a missing/blank value falls back to 20.
    # Fractional values (e.g. 10.5) are kept as-is so server quantities match
    # the editor's mtGeoWastePct(); whole numbers stay int for "10% WASTE" labels.
    _gw              = float(t.get('geoWaste', 20)) if t.get('geoWaste', 20) not in (None, '') else 20.0
    geoWaste         = int(_gw) if _gw.is_integer() else _gw
    pipe_connectors  = int(t.get('pipe_connectors', 0) or 0)
    top_adapters_12  = int(t.get('top_adapters_12', 0) or 0)
    top_adapters_16  = int(t.get('top_adapters_16', 0) or 0)
    min_storage      = float(t.get('min_storage', 0) or 0)
    tank_label       = t.get('tank_label', 'Tank')
    tank_notes       = (t.get('tank_notes', '') or '').strip()

    # ── Optional accessories ─────────────────────────────────────────
    geogrid_top_yd2    = int(t.get('geogrid_top_yd2',    0) or 0)
    geogrid_bottom_yd2 = int(t.get('geogrid_bottom_yd2', 0) or 0)
    large_pipe_18   = int(t.get('large_pipe_18',   0) or 0)
    large_pipe_24   = int(t.get('large_pipe_24',   0) or 0)
    large_pipe_36   = int(t.get('large_pipe_36',   0) or 0)
    large_pipe_gt36 = int(t.get('large_pipe_gt36', 0) or 0)
    large_pipe_qty  = large_pipe_18 + large_pipe_24 + large_pipe_36 + large_pipe_gt36 or int(t.get('large_pipe_qty', 0) or 0)
    liner_on_tank      = bool(t.get('liner_on_tank',  False))
    liner_on_stone     = bool(t.get('liner_on_stone', False))
    ptrow_enabled      = bool(t.get('ptrow_enabled', False))
    ptrow_method       = t.get('ptrow_method', 'volume')
    ptrow_areas        = t.get('ptrow_areas', [])
    ptrow_flow_areas   = t.get('ptrow_flow_areas', [])
    ptrow_layers_req   = t.get('ptrow_layers', 1)
    ptrow_rows_req     = t.get('ptrow_rows', 1)
    FLOW_COEFF         = 0.464

    layer_heights   = cd['layer_heights']
    void_ratio      = cd['void_ratio']
    side_multiplier = cd['side_multiplier']

    tank_height        = layer_heights[layers - 1] if layers <= len(layer_heights) else layer_heights[-1]
    total_system_depth = base_stone + tank_height + cover_stone

    shape_mode = t.get('shape_mode', 'rectangle')

    if shape_mode == 'complex':
        complex_scaled_area  = float(t.get('complex_scaled_area',  0) or 0)
        complex_known_dim    = float(t.get('complex_known_dim',    0) or 0)
        complex_tank_perim   = float(t.get('complex_tank_perim',   0) or 0)
        complex_excav_area   = float(t.get('complex_excav_area',   0) or 0)
        complex_excav_perim  = float(t.get('complex_excav_perim',  0) or 0)

        other_dim    = complex_scaled_area / complex_known_dim if complex_known_dim > 0 else 0
        crates_known = math.floor(complex_known_dim / MODULE_WID) if complex_known_dim > 0 else 0
        crates_other = math.floor(other_dim / MODULE_LEN) if other_dim > 0 else 0
        snapped_known = crates_known * MODULE_WID
        snapped_other = crates_other * MODULE_LEN

        complex_tank_area  = snapped_known * snapped_other
        gross_tank_vol     = complex_tank_area * tank_height
        tank_storage       = gross_tank_vol * void_ratio
        crates_layer       = crates_known * crates_other
        num_crates         = crates_layer * layers
        crates_wide        = crates_known   # alias for display consistency
        crates_long        = crates_other   # alias for display consistency

        if complex_excav_area <= 0:
            complex_excav_area = (snapped_known + 2*perimeter_stone_width) * (snapped_other + 2*perimeter_stone_width)
        if complex_excav_perim <= 0:
            complex_excav_perim = complex_tank_perim + 8*perimeter_stone_width

        total_excav_vol  = complex_excav_area * total_system_depth
        stone_env_vol    = total_excav_vol - gross_tank_vol
        total_stone_stor = stone_env_vol * stone_void
        total_storage    = tank_storage + total_stone_stor

        used_perimeter   = round(complex_tank_perim, 2)
        tank_width       = round(snapped_known, 2)
        tank_length      = round(snapped_other, 2)
        tank_perim       = complex_tank_perim
        outer_width      = round(snapped_known + 2*perimeter_stone_width, 4)
        outer_length     = round(snapped_other + 2*perimeter_stone_width, 4)

    else:
        # Rectangle geometry
        crates_wide    = math.floor(known_width  / MODULE_WID)
        crates_long    = math.floor(known_length / MODULE_LEN)
        tank_width     = crates_wide * MODULE_WID
        tank_length    = crates_long * MODULE_LEN
        crates_layer   = crates_wide * crates_long
        num_crates     = crates_layer * layers
        gross_tank_vol = tank_width * tank_length * tank_height
        tank_storage   = gross_tank_vol * void_ratio

        outer_width    = tank_width  + 2 * perimeter_stone_width
        outer_length   = tank_length + 2 * perimeter_stone_width
        total_excav_vol   = outer_width * outer_length * total_system_depth
        stone_env_vol     = total_excav_vol - gross_tank_vol
        total_stone_stor  = stone_env_vol * stone_void
        total_storage     = tank_storage + total_stone_stor

        used_perimeter = 2 * (tank_width + tank_length)
        tank_perim     = used_perimeter

        complex_scaled_area = complex_known_dim = complex_tank_perim = None
        complex_excav_area  = complex_excav_perim = None
        complex_tank_area   = None
    side_plates    = round(tank_perim * (layers * side_multiplier) / 5.17)

    if config == 'SC':
        base_units    = num_crates
        bottom_plates = crates_layer
    else:
        base_units    = num_crates * 2
        bottom_plates = 0

    # Contingency: round up base_units to next full pallet
    contingency = max(0, math.ceil(base_units / _MT_PALLETS['base']) * _MT_PALLETS['base'] - base_units)

    # Raw geogrid areas for the editor's Auto-Calc (same as single-tank):
    # top = excavation + 2 ft overlap each side, bottom = tank footprint.
    # Complex Shape offsets the excavation outline outward: A + P·d + 4d².
    _mt_grid_overlap = 2.0
    if shape_mode == 'complex':
        grid_top_raw_ft2    = complex_excav_area + complex_excav_perim*_mt_grid_overlap + 4*_mt_grid_overlap**2
        grid_bottom_raw_ft2 = complex_tank_area
    else:
        grid_top_raw_ft2    = (outer_width + 2*_mt_grid_overlap) * (outer_length + 2*_mt_grid_overlap)
        grid_bottom_raw_ft2 = tank_width * tank_length

    # Geotextile
    excav_area = outer_width * outer_length if shape_mode != 'complex' else (complex_excav_area or 0)
    if shape_mode == 'complex':
        geoTank  = round((2*(complex_tank_area or 0) + (complex_tank_perim or 0)*tank_height) * (1 + geoWaste/100.0), 1)
        geoStone = round((2*(complex_excav_area or 0) + (complex_excav_perim or 0)*total_system_depth) * (1 + geoWaste/100.0), 1)
    else:
        tank_top_bottom = 2 * tank_width * tank_length
        tank_sides      = 2 * (tank_width + tank_length) * tank_height
        geoTank  = round((tank_top_bottom + tank_sides) * (1 + geoWaste/100.0), 1)
        geoStone = round((excav_area*2 + outer_width*total_system_depth*2 + outer_length*total_system_depth*2) * (1 + geoWaste/100.0), 1)
    geoTotal = round(geoTank + geoStone, 1)

    # ── Non-woven deduction: geogrid bottom substitutes tank floor fabric ──
    geoTank_yd2     = round(geoTank  / 9, 1)
    geoStone_yd2    = round(geoStone / 9, 1)
    geoTotal_yd2    = round(geoTotal / 9, 1)
    geoTank_yd2_adj = max(0, round(geoTank_yd2 - geogrid_bottom_yd2, 1))

    # ── PT-ROW™ fabric (taco wrap: bottom + 2 long sides + back end) ──
    _ptrow_layer_ht  = layer_heights[0]
    _ptrow_crate_vol = round(MODULE_WID * MODULE_LEN * _ptrow_layer_ht * void_ratio, 4)
    ptrow_layers     = ptrow_stack_layers(ptrow_layers_req, layers)
    ptrow_rows       = ptrow_row_count(ptrow_rows_req)
    _ptrow_pos_vol   = round(MODULE_WID * MODULE_LEN * layer_heights[ptrow_layers - 1] * void_ratio, 4)

    ptrow_positions_req = 0
    if ptrow_enabled:
        if ptrow_method == 'flow' and ptrow_flow_areas:
            for area in ptrow_flow_areas:
                cfs = float(area.get('cfs', 0) or 0)
                ptrow_positions_req += math.ceil(cfs / FLOW_COEFF) if FLOW_COEFF > 0 else 0
        elif ptrow_areas:
            for area in ptrow_areas:
                wqv = float(area.get('wqv', 0) or 0)
                pct = float(area.get('pct', 10) or 10)
                # Round to 2 dp BEFORE ceil — matches single-tank index() (pt_vol = round(..., 2))
                pt_vol = round(wqv * pct / 100.0, 2)
                ptrow_positions_req += math.ceil(pt_vol / _ptrow_pos_vol) if _ptrow_pos_vol > 0 else 0

    _ptl = ptrow_layout(ptrow_positions_req, ptrow_layers, ptrow_rows, layer_heights, geoWaste)
    ptrow_total_crates = _ptl['crates']
    ptrow_woven_yd2    = _ptl['yd2']

    # ── PVC / Geomembrane liner ────────────────────────────────────────
    # geoTank / geoStone already include the geotextile waste %, so it is
    # not applied a second time here.
    liner_tank_yd2  = math.ceil(geoTank  / 9) if liner_on_tank  else 0
    liner_stone_yd2 = math.ceil(geoStone / 9) if liner_on_stone else 0
    liner_total_yd2 = liner_tank_yd2 + liner_stone_yd2
    stone_yd3  = round(stone_env_vol * 1.10 / 27, 1)
    stone_tons = round(stone_env_vol * 1.10 * 100 / 2000, 2)

    # Stone by layer
    stone_top_gross   = round(excav_area * cover_stone, 1)
    stone_top_net     = round(stone_top_gross * stone_void, 1)
    stone_perim_gross = round((excav_area - tank_width * tank_length) * tank_height, 1)
    stone_perim_net   = round(stone_perim_gross * stone_void, 1)
    stone_base_gross  = round(excav_area * base_stone, 1)
    stone_base_net    = round(stone_base_gross * stone_void, 1)

    # Per-layer net-storage inclusion toggles (default = included). The
    # included-layer net sum is the authoritative stone storage (matches the
    # single-tank model). Excluding a layer drops its storage CREDIT only —
    # the stone is still placed, so stone_yd3 / stone_tons stay gross-based.
    def _inc(key):
        v = t.get(key, True)
        if isinstance(v, str):
            return v == '1' or v.lower() == 'true'
        return bool(v)
    stone_top_included   = _inc('stone_top_included')
    stone_perim_included = _inc('stone_perim_included')
    stone_base_included  = _inc('stone_base_included')
    stone_layer_total_net = round(
        (stone_top_net   if stone_top_included   else 0.0) +
        (stone_perim_net if stone_perim_included else 0.0) +
        (stone_base_net  if stone_base_included  else 0.0), 1)
    total_stone_stor = stone_layer_total_net
    total_storage    = round(tank_storage + total_stone_stor, 1)

    # Cover / load
    cover_depth = round(surface_elev - (tank_bottom_elev + tank_height), 2)
    min_cover   = cd['min_cover'].get(traffic_load, 1.0)
    max_cover   = cd['max_cover']
    cover_ok    = cover_depth >= min_cover
    max_cover_ok = cover_depth <= max_cover

    dead_load_psi   = round(cover_stone * 120 / 144, 2)
    max_str         = cd['max_strength']
    fos_dead        = round(max_str / dead_load_psi, 2) if dead_load_psi > 0 else None

    # ASTM F2787 live load — uses the verified calc_astm_f2787_truck() formulas
    # (fixes the IM-depth-dependency + spread-formula bugs from the old inline
    # copy), while preserving this function's existing split of cover_stone
    # (dead load, above) vs. cover_depth (live load, below) exactly as before —
    # only the live-load FORMULA changed, not which cover variable feeds which output.
    _ll_detail = calc_astm_f2787_truck(traffic_load, cover_depth, config) if cover_depth > 0 else None
    ll_psi = _ll_detail['ll_psi'] if _ll_detail else None
    total_press = round((ll_psi or 0) + dead_load_psi, 3)
    fos_ll = round(max_str / total_press, 2) if total_press > 0 else None

    storage_ok = (total_storage >= min_storage) if min_storage > 0 else None

    return {
        # Identity
        'tank_label':      tank_label,
        'tank_notes':      tank_notes,
        'config':          config,
        'layers':          layers,
        'shape_mode':      shape_mode,
        'complex_scaled_area':  complex_scaled_area  if shape_mode == 'complex' else None,
        'complex_known_dim':    complex_known_dim     if shape_mode == 'complex' else None,
        'complex_tank_perim':   complex_tank_perim    if shape_mode == 'complex' else None,
        'complex_excav_area':   complex_excav_area    if shape_mode == 'complex' else None,
        'complex_excav_perim':  complex_excav_perim   if shape_mode == 'complex' else None,
        'traffic_load':    traffic_load,
        # Geometry
        'tank_width':      round(tank_width, 2),
        'tank_length':     round(tank_length, 2),
        'tank_height':     round(tank_height, 3),
        'tank_footprint':  round(tank_width * tank_length, 1),
        'used_perimeter':  round(used_perimeter, 2),
        'outer_width':     round(outer_width, 2),
        'outer_length':    round(outer_length, 2),
        'total_system_depth': round(total_system_depth, 3),
        'crates_wide':     crates_wide,
        'crates_long':     crates_long,
        'crates_layer':    crates_layer,
        'num_crates':      num_crates,
        # Storage
        'tank_storage':    round(tank_storage, 1),
        'stone_storage':   round(total_stone_stor, 1),
        'total_storage':   round(total_storage, 1),
        'est_install_hours': round(tank_storage / 1413, 1),
        'recommended_top_adapters': int(tank_storage // 3532),
        'min_storage':     min_storage,
        'storage_ok':      storage_ok,
        # BOM
        'base_units':      base_units,
        'side_plates':     side_plates,
        'bottom_plates':   bottom_plates,
        'pipe_connectors': pipe_connectors,
        'top_adapters_12': top_adapters_12,
        'top_adapters_16': top_adapters_16,
        'contingency':     contingency,
        # Geotextile
        'geoTank':         geoTank,
        'geoStone':        geoStone,
        'geoTotal':        geoTotal,
        'geoTank_yd2':     geoTank_yd2,
        'geoStone_yd2':    geoStone_yd2,
        'geoTotal_yd2':    geoTotal_yd2,
        'geoTank_yd2_adj': geoTank_yd2_adj,
        'geoWaste':        geoWaste,
        # PT-ROW™
        'ptrow_enabled':      ptrow_enabled,
        'ptrow_method':       ptrow_method,
        'ptrow_areas':        ptrow_areas,
        'ptrow_flow_areas':   ptrow_flow_areas,
        'ptrow_total_crates': ptrow_total_crates,
        'ptrow_woven_yd2':    ptrow_woven_yd2,
        'ptrow_layers':       ptrow_layers,
        'ptrow_rows':         ptrow_rows,
        'ptrow_per_row':      _ptl['per_row'],
        'ptrow_crate_vol':    _ptrow_crate_vol,
        'ptrow_layer_ht':     round(_ptrow_layer_ht, 4),
        # Geogrid
        'grid_top_raw_ft2':    round(grid_top_raw_ft2, 4),
        'grid_bottom_raw_ft2': round(grid_bottom_raw_ft2, 4),
        'geogrid_top_yd2':    geogrid_top_yd2,
        'geogrid_bottom_yd2': geogrid_bottom_yd2,
        # Liner
        'liner_on_tank':   liner_on_tank,
        'liner_on_stone':  liner_on_stone,
        'liner_tank_yd2':  liner_tank_yd2,
        'liner_stone_yd2': liner_stone_yd2,
        'liner_total_yd2': liner_total_yd2,
        # Liner-protection non-woven (AQ-100-03.4 Note C): one matching
        # non-woven layer per selected liner envelope. Equals the liner qty.
        # Powers the dashboard rail/cumulative rows; the quote PDF Line I
        # derives the same value independently from cum_liner_total.
        'liner_prot_total_yd2': liner_total_yd2,
        # Large pipe
        'large_pipe_qty': large_pipe_qty,
        # Stone backfill
        'stone_yd3':       stone_yd3,
        'stone_tons':      stone_tons,
        'stone_top_gross': stone_top_gross,  'stone_top_net':   stone_top_net,
        'stone_perim_gross': stone_perim_gross, 'stone_perim_net': stone_perim_net,
        'stone_base_gross': stone_base_gross,  'stone_base_net':  stone_base_net,
        'stone_top_included':   stone_top_included,
        'stone_perim_included': stone_perim_included,
        'stone_base_included':  stone_base_included,
        'stone_layer_total_net': stone_layer_total_net,
        # Elevations
        'surface_elev':    surface_elev,
        'tank_bottom_elev': tank_bottom_elev,
        'tank_top_elev':   round(tank_bottom_elev + tank_height, 3),
        'cover_depth':     cover_depth,
        'min_cover':       min_cover,
        'max_cover':       max_cover,
        'cover_ok':        cover_ok,
        'max_cover_ok':    max_cover_ok,
        # Loads
        'dead_load_psi':   dead_load_psi,
        'max_strength':    max_str,
        'fos_dead':        fos_dead,
        'll_psi':          ll_psi,
        'total_press':     total_press,
        'fos_ll':          fos_ll,
        # Stone inputs (for display)
        'perimeter_stone_width': perimeter_stone_width,
        'cover_stone':     cover_stone,
        'base_stone':      base_stone,
        'stone_void':      stone_void,
    }


def cumulative_bom(tank_results):
    """Sum BOM quantities across all tanks."""
    bom = {
        'base_units': 0, 'side_plates': 0, 'bottom_plates': 0,
        'pipe_connectors': 0, 'top_adapters_12': 0, 'top_adapters_16': 0,
        'contingency': 0,
        'tank_storage': 0.0, 'stone_storage': 0.0, 'total_storage': 0.0,
        'geoTank': 0.0, 'geoStone': 0.0, 'geoTotal': 0.0,
        'geoTank_yd2': 0.0, 'geoStone_yd2': 0.0, 'geoTotal_yd2': 0.0,
        'geoTank_yd2_adj': 0.0,
        'stone_yd3': 0.0, 'stone_tons': 0.0,
        'ptrow_total_crates': 0, 'ptrow_woven_yd2': 0,
        'geogrid_top_yd2': 0, 'geogrid_bottom_yd2': 0,
        'liner_tank_yd2': 0, 'liner_stone_yd2': 0, 'liner_total_yd2': 0,
        'liner_prot_total_yd2': 0,
        'large_pipe_qty': 0,
    }
    for r in tank_results:
        for k in bom:
            bom[k] = round(bom[k] + r.get(k, 0), 2)
    # Re-compute cumulative contingency as pallet-rounding of cumulative base_units
    bom['contingency'] = max(0,
        math.ceil(bom['base_units'] / _MT_PALLETS['base']) * _MT_PALLETS['base'] - bom['base_units'])
    return bom


# ══════════════════════════════════════════════════════════════════
#  ROUTE: /multi  —  main Multi-Tank page
# ══════════════════════════════════════════════════════════════════
@app.route('/multi', methods=['GET'])
def multi_index():
    return render_template('multi_tank.html')


# ══════════════════════════════════════════════════════════════════
#  ROUTE: /multi/calculate  —  JSON API called by JS
# ══════════════════════════════════════════════════════════════════
@app.route('/multi/calculate', methods=['POST'])
def multi_calculate():
    """
    Receives JSON array of tank dicts.
    Returns JSON with per-tank results + cumulative BOM.
    """
    try:
        data  = request.get_json(force=True)
        tanks = data.get('tanks', [])
        if not tanks:
            return jsonify({'error': 'No tanks provided'}), 400

        results = [calc_tank(t) for t in tanks]
        cum_bom  = cumulative_bom(results)

        def bom_row(key, qty):
            w = round(qty * _MT_WEIGHTS.get(key, 0), 1)
            p = math.ceil(qty / _MT_PALLETS[key]) if qty > 0 and key in _MT_PALLETS else 0
            return {'qty': qty, 'weight_lbs': w, 'pallets': p}

        bom_detail = {
            'base_units':      bom_row('base',       cum_bom['base_units']),
            'side_plates':     bom_row('side',       cum_bom['side_plates']),
            'bottom_plates':   bom_row('bottom',     cum_bom['bottom_plates']),
            'pipe_connectors': bom_row('pipe',       cum_bom['pipe_connectors']),
            'top_adapters_12': bom_row('adapter12',  cum_bom['top_adapters_12']),
            'top_adapters_16': bom_row('adapter16',  cum_bom['top_adapters_16']),
            'contingency':     bom_row('base',       cum_bom['contingency']),
        }
        total_weight  = sum(v['weight_lbs'] for v in bom_detail.values())
        total_pallets = sum(v['pallets']     for v in bom_detail.values())

        return jsonify({
            'tank_results': results,
            'cumulative':   cum_bom,
            'bom_detail':   bom_detail,
            'total_weight': round(total_weight, 1),
            'total_pallets': total_pallets,
        })
    except Exception as exc:
        import traceback
        return jsonify({'error': str(exc), 'trace': traceback.format_exc()}), 500


# ══════════════════════════════════════════════════════════════════
#  CRATE COMPARISON (BETA)  -  value-engineering estimator
#
#  Compares an AquaCell system against a generic competitor crate
#  system on a QUANTITIES-ONLY basis (no cost), sized to an equal
#  required storage volume. Each system is sized BY ITS OWN RULES:
#  its own per-module storage, its own stone envelope (base / cover /
#  perimeter / stone void). Efficiency is computed identically for
#  both (total storage / total excavated field) so it is a fair,
#  apples-to-apples, this-tool system-scale figure - deliberately
#  NOT the same as a vendor's single-chamber sheet number.
#
#  Mode A: user transcribes a real competitor design; the target
#          storage is derived from that competitor system.
#  Mode B: user types a target storage; the competitor system is
#          ESTIMATED to meet it (clearly stamped, not a vendor design).
#
#  Sizing is client-side JS for the on-screen table; this server
#  helper re-derives the same numbers from raw inputs so the PDF is
#  authoritative and self-contained (never trusts JS-computed values).
# ══════════════════════════════════════════════════════════════════
def _cc_size_system(sysd, required_storage_cf):
    """Size one crate system to meet a required storage volume, by its
    own rules. `sysd` is a per-system input dict. Returns a result dict
    of quantities. Pure geometry; no cost."""
    def f(key, default=0.0):
        try:
            return float(sysd.get(key, default) or default)
        except (TypeError, ValueError):
            return default

    label            = str(sysd.get('label', 'System')).strip() or 'System'
    module_len_ft    = f('module_len_ft')
    module_wid_ft    = f('module_wid_ft')
    module_height_ft = f('module_height_ft')
    storage_per_cf   = f('storage_per_module_cf')
    layers           = max(1, int(f('layers', 1)))
    stone_base_ft    = f('stone_base_ft')
    stone_cover_ft   = f('stone_cover_ft')
    stone_perim_ft   = f('stone_perimeter_ft')
    stone_void_pct   = f('stone_void_pct')

    module_plan_area = module_len_ft * module_wid_ft            # sf (one module footprint)

    # Modules needed to meet required storage (whole modules, snap up).
    if storage_per_cf > 0:
        modules = math.ceil(required_storage_cf / storage_per_cf)
    else:
        modules = 0
    modules = max(modules, 0)

    # Footprint = modules per layer laid out in plan.
    modules_per_layer = math.ceil(modules / layers) if layers > 0 else modules
    footprint_sf      = modules_per_layer * module_plan_area

    # Approximate a square-ish footprint L x W for reporting (informational).
    fp_side = math.sqrt(footprint_sf) if footprint_sf > 0 else 0.0

    system_height_ft = module_height_ft * layers

    # Excavated field: footprint expanded by the stone perimeter on all sides,
    # by the full field depth (base + system height + cover).
    field_len = fp_side + 2 * stone_perim_ft
    field_wid = fp_side + 2 * stone_perim_ft
    field_footprint_sf = field_len * field_wid
    field_depth_ft = stone_base_ft + system_height_ft + stone_cover_ft
    excavation_cf = field_footprint_sf * field_depth_ft

    # Module (crate) storage provided.
    crate_storage_cf = modules * storage_per_cf

    # Module displacement volume (solid bounding volume of all modules).
    module_bounding_cf = module_plan_area * module_height_ft * modules
    # Stone envelope volume = excavated field minus the module bounding volume.
    stone_env_cf = max(excavation_cf - module_bounding_cf, 0.0)
    stone_storage_cf = stone_env_cf * (stone_void_pct / 100.0)

    total_storage_cf = crate_storage_cf + stone_storage_cf

    # System-scale efficiency (this tool's basis, identical both systems).
    efficiency_pct = (total_storage_cf / excavation_cf * 100.0) if excavation_cf > 0 else 0.0

    # Geotextile wrap = outer surface area of the field envelope (all 6 faces).
    wrap_sf = (2 * field_footprint_sf) + (2 * field_len * field_depth_ft) + (2 * field_wid * field_depth_ft)

    return {
        'label':             label,
        'modules':           int(modules),
        'layers':            int(layers),
        'module_plan_area_sf': round(module_plan_area, 3),
        'footprint_sf':      round(footprint_sf, 1),
        'footprint_side_ft': round(fp_side, 1),
        'system_height_ft':  round(system_height_ft, 2),
        'field_depth_ft':    round(field_depth_ft, 2),
        'excavation_cf':     round(excavation_cf, 1),
        'excavation_cy':     round(excavation_cf / 27.0, 1),
        'crate_storage_cf':  round(crate_storage_cf, 1),
        'stone_env_cf':      round(stone_env_cf, 1),
        'stone_storage_cf':  round(stone_storage_cf, 1),
        'stone_backfill_cf': round(stone_env_cf, 1),
        'stone_backfill_cy': round(stone_env_cf / 27.0, 1),
        'wrap_sf':           round(wrap_sf, 1),
        'wrap_sy':           round(wrap_sf / 9.0, 1),
        'total_storage_cf':  round(total_storage_cf, 1),
        'efficiency_pct':    round(efficiency_pct, 1),
    }


def calc_crate_comparison(payload):
    """Compute the AquaCell-vs-competitor comparison from raw inputs.
    Returns a dict with both sized systems, the deltas, and echo of mode."""
    mode = (payload.get('mode') or 'A').upper()
    aqua_in = payload.get('aquacell', {}) or {}
    comp_in = payload.get('competitor', {}) or {}

    def f(d, key, default=0.0):
        try:
            return float(d.get(key, default) or default)
        except (TypeError, ValueError):
            return default

    # Determine required storage volume (the held-constant basis).
    if mode == 'B':
        required_storage_cf = f(payload, 'required_storage_cf')
        if required_storage_cf <= 0:
            return {'error': 'Enter a required storage volume (cf) for Mode B.'}
    else:
        # Mode A: derive target from the competitor system as specified.
        comp_modules = max(0, int(f(comp_in, 'modules', 0)))
        comp_storage_each = f(comp_in, 'storage_per_module_cf')
        if comp_modules <= 0 or comp_storage_each <= 0:
            return {'error': 'Mode A requires competitor module count and per-module storage.'}
        # Target = competitor CRATE storage (module storage only, apples-to-apples
        # sizing driver; each system then adds its own stone credit on top).
        required_storage_cf = comp_modules * comp_storage_each

    # In Mode A the competitor is sized as specified (fixed module count),
    # not re-derived. In Mode B the competitor is sized to the target.
    if mode == 'A':
        comp_fixed = dict(comp_in)
        comp_storage_each = f(comp_in, 'storage_per_module_cf')
        comp_modules = max(0, int(f(comp_in, 'modules', 0)))
        comp_required = comp_modules * comp_storage_each
        comp_res = _cc_size_system(comp_fixed, comp_required)
        # guard: snap-up could add one module; force exact specified count.
        comp_res['modules'] = comp_modules
    else:
        comp_res = _cc_size_system(comp_in, required_storage_cf)

    aqua_res = _cc_size_system(aqua_in, required_storage_cf)

    # Deltas (AquaCell minus competitor). Negative = AquaCell uses less.
    def delta(a, b):
        return round(a - b, 1)
    def pct(a, b):
        return round((a - b) / b * 100.0, 1) if b else 0.0

    deltas = {
        'modules':          {'d': aqua_res['modules'] - comp_res['modules'],
                             'p': pct(aqua_res['modules'], comp_res['modules'])},
        'footprint_sf':     {'d': delta(aqua_res['footprint_sf'], comp_res['footprint_sf']),
                             'p': pct(aqua_res['footprint_sf'], comp_res['footprint_sf'])},
        'system_height_ft': {'d': delta(aqua_res['system_height_ft'], comp_res['system_height_ft']),
                             'p': pct(aqua_res['system_height_ft'], comp_res['system_height_ft'])},
        'excavation_cy':    {'d': delta(aqua_res['excavation_cy'], comp_res['excavation_cy']),
                             'p': pct(aqua_res['excavation_cy'], comp_res['excavation_cy'])},
        'stone_backfill_cy':{'d': delta(aqua_res['stone_backfill_cy'], comp_res['stone_backfill_cy']),
                             'p': pct(aqua_res['stone_backfill_cy'], comp_res['stone_backfill_cy'])},
        'wrap_sy':          {'d': delta(aqua_res['wrap_sy'], comp_res['wrap_sy']),
                             'p': pct(aqua_res['wrap_sy'], comp_res['wrap_sy'])},
        'total_storage_cf': {'d': delta(aqua_res['total_storage_cf'], comp_res['total_storage_cf']),
                             'p': pct(aqua_res['total_storage_cf'], comp_res['total_storage_cf'])},
        'efficiency_pct':   {'d': delta(aqua_res['efficiency_pct'], comp_res['efficiency_pct']),
                             'p': pct(aqua_res['efficiency_pct'], comp_res['efficiency_pct'])},
    }

    return {
        'mode':                mode,
        'required_storage_cf': round(required_storage_cf, 1),
        'aquacell':            aqua_res,
        'competitor':          comp_res,
        'deltas':              deltas,
    }


def build_crate_comparison_pdf(inputs, results, project_name=None):
    """Single-page quantities-only comparison submittal PDF."""
    buffer = io.BytesIO()
    c = canvas.Canvas(buffer, pagesize=letter)
    generated_str = datetime.datetime.now().strftime('%m/%d/%Y %I:%M %p')

    band_h = 64
    c.setFillColor(NAVY)
    c.rect(0, PH - band_h, PW, band_h, fill=1, stroke=0)
    logo_path = os.path.join(app.static_folder, 'Wavin logo white.png')
    if logo_path and os.path.exists(logo_path):
        try:
            img = ImageReader(logo_path)
            c.drawImage(img, LM, PH - band_h + 8, width=160, height=46,
                        preserveAspectRatio=True, mask='auto')
        except Exception:
            pass
    c.setFillColor(WHITE)
    c.setFont(_F_HEAD, 14)
    c.drawRightString(PW - RM, PH - 24, 'AquaCell Design Verification Dashboard')
    c.setFont(_F_REG, 9)
    c.setFillColor(colors.HexColor('#93c5fd'))
    c.drawRightString(PW - RM, PH - 37, 'Crate Comparison (BETA) - Value-Engineering Estimate')
    c.setFont(_F_REG, 7)
    c.setFillColor(colors.HexColor('#94a3b8'))
    c.drawRightString(PW - RM, PH - 50, generated_str)

    y = PH - band_h - 10
    if project_name:
        c.setFillColor(GRAY)
        c.setFont(_F_BOLD, 9)
        c.drawString(LM, y, f'Project: {project_name}')
        y -= 16

    mode = results.get('mode', 'A')
    aq = results['aquacell']
    cp = results['competitor']

    basis_rows = [
        ('Comparison Mode',        'A - Specified competitor design' if mode == 'A'
                                    else 'B - Estimated competitor system'),
        ('Required Storage (basis)', f"{results['required_storage_cf']:,.1f} cf"),
        ('AquaCell System',        aq['label']),
        ('Competitor System',      cp['label']),
    ]
    y = _draw_section_kv(c, y, 'BASIS OF COMPARISON', basis_rows, ncols=2)

    # Mode B estimate stamp.
    if mode == 'B':
        bar_h = 16
        c.setFillColor(AMBER)
        c.rect(LM, y - bar_h, CW, bar_h, fill=1, stroke=0)
        c.setFillColor(WHITE)
        c.setFont(_F_BOLD, 8.5)
        c.drawString(LM + 8, y - bar_h + 4,
                     'ESTIMATED - competitor system is a preliminary estimate, NOT a manufacturer-engineered design.')
        y -= (bar_h + 8)

    # ── Comparison table ──
    bar_h = 16
    c.setFillColor(BLUE)
    c.rect(LM, y - bar_h, CW, bar_h, fill=1, stroke=0)
    c.setFillColor(WHITE)
    c.setFont(_F_HEAD, 9)
    c.drawString(LM + 8, y - bar_h + 4, 'SIDE-BY-SIDE QUANTITIES (NO COST)')
    y -= bar_h

    rows = [
        ('Modules / chambers needed',   f"{aq['modules']:,}",           f"{cp['modules']:,}",           results['deltas']['modules']),
        ('Footprint (sf)',              f"{aq['footprint_sf']:,.1f}",   f"{cp['footprint_sf']:,.1f}",   results['deltas']['footprint_sf']),
        ('System height (ft)',          f"{aq['system_height_ft']:,.2f}", f"{cp['system_height_ft']:,.2f}", results['deltas']['system_height_ft']),
        ('Excavation volume (cy)',      f"{aq['excavation_cy']:,.1f}",  f"{cp['excavation_cy']:,.1f}",  results['deltas']['excavation_cy']),
        ('Stone backfill (cy)',         f"{aq['stone_backfill_cy']:,.1f}", f"{cp['stone_backfill_cy']:,.1f}", results['deltas']['stone_backfill_cy']),
        ('Geotextile wrap (sy)',        f"{aq['wrap_sy']:,.1f}",        f"{cp['wrap_sy']:,.1f}",        results['deltas']['wrap_sy']),
        ('Total storage provided (cf)', f"{aq['total_storage_cf']:,.1f}", f"{cp['total_storage_cf']:,.1f}", results['deltas']['total_storage_cf']),
        ('System-scale efficiency (%)', f"{aq['efficiency_pct']:,.1f}%", f"{cp['efficiency_pct']:,.1f}%", results['deltas']['efficiency_pct']),
    ]

    col_metric = LM + 8
    col_aq     = LM + 250
    col_cp     = LM + 350
    col_delta  = LM + 450
    row_h = 18
    header_h = 15

    c.setFillColor(MGRAY)
    c.rect(LM, y - header_h, CW, header_h, fill=1, stroke=0)
    c.setFillColor(BLACK)
    c.setFont(_F_BOLD, 7.5)
    c.drawString(col_metric, y - header_h + 4, 'METRIC')
    c.drawString(col_aq, y - header_h + 4, 'AQUACELL')
    c.drawString(col_cp, y - header_h + 4, 'COMPETITOR')
    c.drawString(col_delta, y - header_h + 4, 'DELTA (AC - COMP)')
    y -= header_h

    for i, (metric, aqv, cpv, dl) in enumerate(rows):
        rh = row_h
        c.setFillColor(LGRAY if i % 2 == 0 else WHITE)
        c.setStrokeColor(MGRAY)
        c.setLineWidth(0.5)
        c.rect(LM, y - rh, CW, rh, fill=1, stroke=1)
        c.setFillColor(BLACK)
        c.setFont(_F_REG, 8)
        c.drawString(col_metric, y - rh + 5, metric)
        c.setFont(_F_BOLD, 8)
        c.drawString(col_aq, y - rh + 5, aqv)
        c.drawString(col_cp, y - rh + 5, cpv)
        d_val = dl.get('d', 0)
        d_pct = dl.get('p', 0)
        higher_is_better = metric.startswith('System-scale efficiency') or metric.startswith('Total storage')
        if d_val == 0:
            c.setFillColor(GRAY)
        elif (d_val < 0) != higher_is_better:
            c.setFillColor(GREEN)
        else:
            c.setFillColor(RED)
        sign = '+' if d_val > 0 else ''
        c.drawString(col_delta, y - rh + 5, f"{sign}{d_val:,.1f} ({sign}{d_pct:,.1f}%)")
        y -= rh

    y -= 10

    note_lines = [
        'BASIS & DISCLAIMER',
        'Both systems sized to an equal required storage volume, each by its own rules (own per-module storage,',
        'own stone envelope: base / cover / perimeter / stone void). System-scale efficiency = total storage /',
        'total excavated field, computed identically for both systems; it is this tool\'s figure and differs from a',
        'vendor\'s single-module sheet value. Competitor values are USER-SUPPLIED. This is an internal',
        'value-engineering estimate for reference only - not a manufacturer-engineered design or a published',
        'competitive claim. Quantities only; no cost figures are implied.',
    ]
    c.setFillColor(GRAY)
    for i, ln in enumerate(note_lines):
        if i == 0:
            c.setFont(_F_BOLD, 8)
            c.setFillColor(BLACK)
        else:
            c.setFont(_F_REG, 7)
            c.setFillColor(GRAY)
        c.drawString(LM, y, ln)
        y -= 10

    c.showPage()
    c.save()
    buffer.seek(0)
    return buffer


# ══════════════════════════════════════════════════════════════════
#  SITE OVERLAY (BETA)  —  conceptual tank footprint over a plan page
#  Receives a client-composited JPEG (base64) and drops it onto a
#  letter page with header + disclaimer. No calc engine: the picture
#  is built in the browser; the server only wraps it as a submittal.
# ══════════════════════════════════════════════════════════════════
_SITE_OVERLAY_DISCLAIMER_TEXT = (
    "This site overlay is a CONCEPTUAL VISUAL AID only and is NOT TO SCALE FOR MEASUREMENT. "
    "The tank footprint shown is positioned by hand over a raster (image) copy of the plan; it is "
    "NOT a surveyed or CAD-accurate placement. Any dimension, area, or setback read from this "
    "overlay is approximate and MUST NOT be used for construction, permitting, or takeoff. Refer to "
    "the stamped plans and a project-specific measurement (e.g. CAD / Bluebeam) as the source of "
    "truth for all dimensions and quantities. AquaCell module dimensions follow published product "
    "data. FINAL LAYOUTS, CAPACITIES, AND INSTALLATION DEPTHS MUST BE CONFIRMED BY A LICENSED "
    "PROFESSIONAL ENGINEER."
)
_SITE_OVERLAY_BOLD_TRIGGERS = ['NOT TO SCALE FOR MEASUREMENT', 'NOT', 'MUST NOT', 'source of truth',
                               'MUST BE CONFIRMED BY A LICENSED PROFESSIONAL ENGINEER']


def build_site_overlay_pdf(image_data_url, project_name=None, meta=None):
    """One-page conceptual submittal PDF wrapping a client-composited
    site overlay image. image_data_url is a 'data:image/jpeg;base64,...'
    string produced by the browser canvas. meta is an optional dict; its
    'tanks' key is a list of {label, config, tank_wl, view_mode} dicts, one
    per tank on the plan, each rendered as its own caption line. Flat
    meta.config/tank_wl/view_mode keys are a legacy single-tank fallback.
    Returns a BytesIO buffer positioned at 0."""
    import base64 as _b64
    meta = meta or {}
    buffer = io.BytesIO()
    c = canvas.Canvas(buffer, pagesize=letter)
    generated_str = datetime.datetime.now().strftime('%m/%d/%Y %I:%M %p')

    # ── header band (matches other submittal PDFs) ──
    band_h = 64
    c.setFillColor(NAVY)
    c.rect(0, PH - band_h, PW, band_h, fill=1, stroke=0)
    logo_path = os.path.join(app.static_folder, 'Wavin logo white.png')
    if logo_path and os.path.exists(logo_path):
        try:
            img = ImageReader(logo_path)
            c.drawImage(img, LM, PH - band_h + 8, width=160, height=46,
                        preserveAspectRatio=True, mask='auto')
        except Exception:
            pass
    c.setFillColor(WHITE)
    c.setFont(_F_HEAD, 14)
    c.drawRightString(PW - RM, PH - 24, 'AquaCell® Design Verification Dashboard')
    c.setFont(_F_REG, 9)
    c.setFillColor(colors.HexColor('#93c5fd'))
    c.drawRightString(PW - RM, PH - 37, 'Site Overlay \u2014 Conceptual Submittal')
    c.setFont(_F_REG, 7)
    c.setFillColor(colors.HexColor('#94a3b8'))
    c.drawRightString(PW - RM, PH - 50, generated_str)
    y = PH - band_h - 10

    if project_name:
        c.setFillColor(GRAY)
        c.setFont(_F_BOLD, 9)
        c.drawString(LM, y, f'Project: {project_name}')
        y -= 15

    # ── caption block: one line per tank when the plan has more than one.
    #    meta['tanks'] is a list of {label, config, tank_wl, view_mode} dicts;
    #    the flat meta.config/tank_wl/view_mode keys are a legacy single-tank
    #    fallback for any caller that hasn't been updated to the list form. ──
    tanks_meta = meta.get('tanks')
    if tanks_meta is None:
        tanks_meta = [meta] if (meta.get('config') or meta.get('tank_wl') or meta.get('view_mode')) else []

    CAPTION_FONT, CAPTION_SIZE, CAPTION_LINE_H = _F_BOLD, 10, 13
    caption_max_width = CW - 4  # small margin so text never touches the edge

    def _fit_caption_line(text):
        """Truncate with an ellipsis so a long user-entered label can never
        run past the page's usable width (labels are arbitrary-length input,
        unlike the bounded config/dimension text)."""
        if c.stringWidth(text, CAPTION_FONT, CAPTION_SIZE) <= caption_max_width:
            return text
        while text and c.stringWidth(text + '...', CAPTION_FONT, CAPTION_SIZE) > caption_max_width:
            text = text[:-1]
        return (text + '...') if text else '...'

    caption_lines = []
    for t in tanks_meta:
        cap_bits = []
        if t.get('config'):
            cap_bits.append(f"AquaCell {t['config']}")
        if t.get('tank_wl'):
            cap_bits.append(str(t['tank_wl']))
        if t.get('view_mode'):
            cap_bits.append(str(t['view_mode']))
        line = '  |  '.join(cap_bits)
        if t.get('label'):
            line = f"{t['label']}:  {line}" if line else str(t['label'])
        if line:
            caption_lines.append(_fit_caption_line(line))

    # Title bar height + image box floor are fixed regardless of how many
    # caption lines there are, so the caption block can be bounded against
    # them -- otherwise enough tanks could push the image (and even the
    # disclaimer) off the bottom of the page.
    bar_h = 16
    disc_h = _disclaimer_box_height(_SITE_OVERLAY_DISCLAIMER_TEXT)
    box_bottom = 40 + disc_h + 10
    MIN_IMG_H = 160  # smallest the overlay image box is allowed to shrink to
    caption_budget = y - bar_h - box_bottom - MIN_IMG_H
    max_caption_lines = max(0, int(caption_budget // CAPTION_LINE_H))

    if len(caption_lines) > max_caption_lines:
        if max_caption_lines >= 1:
            kept = caption_lines[:max_caption_lines - 1] if max_caption_lines > 1 else []
            hidden = len(caption_lines) - len(kept)
            kept.append(f'+ {hidden} more tank{"s" if hidden != 1 else ""} (see canvas labels)')
            caption_lines = kept
        else:
            caption_lines = []  # no room at all -- protect the image over the caption

    if caption_lines:
        c.setFillColor(GRAY)
        c.setFont(CAPTION_FONT, CAPTION_SIZE)
        for line in caption_lines:
            c.drawString(LM, y, line)
            y -= CAPTION_LINE_H
        y -= 2

    # ── title bar over the image ──
    c.setFillColor(BLUE)
    c.rect(LM, y - bar_h, CW, bar_h, fill=1, stroke=0)
    c.setFillColor(WHITE)
    c.setFont(_F_HEAD, 9)
    c.drawString(LM + 8, y - bar_h + 4,
                 'CONCEPTUAL SITE OVERLAY \u2014 SHADED = AQUACELL FOOTPRINT (NOT TO SCALE)')
    box_top = y - bar_h

    # ── image box, sized to leave room for the disclaimer ──
    box_h = box_top - box_bottom
    c.setFillColor(WHITE)
    c.setStrokeColor(MGRAY)
    c.setLineWidth(0.5)
    c.rect(LM, box_bottom, CW, box_h, fill=1, stroke=1)

    # ── decode and draw the composited overlay, letterboxed to fit ──
    try:
        raw = image_data_url
        if ',' in raw:
            raw = raw.split(',', 1)[1]
        img_bytes = _b64.b64decode(raw)
        img_reader = ImageReader(io.BytesIO(img_bytes))
        iw, ih = img_reader.getSize()
        avail_w = CW - 12
        avail_h = box_h - 12
        if iw > 0 and ih > 0 and avail_w > 0 and avail_h > 0:
            scale = min(avail_w / iw, avail_h / ih)
            draw_w = iw * scale
            draw_h = ih * scale
            draw_x = LM + 6 + (avail_w - draw_w) / 2.0
            draw_y = box_bottom + 6 + (avail_h - draw_h) / 2.0
            c.drawImage(img_reader, draw_x, draw_y, width=draw_w, height=draw_h,
                        preserveAspectRatio=True, mask=None)
    except Exception as exc:
        c.setFillColor(colors.HexColor('#b91c1c'))
        c.setFont(_F_BOLD, 10)
        c.drawString(LM + 12, box_bottom + box_h / 2.0,
                     f'Overlay image could not be embedded: {exc}')

    _draw_disclaimer_block(c, 40, disclaimer_lines_raw=_SITE_OVERLAY_DISCLAIMER_TEXT,
                            bold_triggers=_SITE_OVERLAY_BOLD_TRIGGERS)
    c.showPage()
    c.save()
    buffer.seek(0)
    return buffer


# ══════════════════════════════════════════════════════════════════
#  PDF BUILDER — Site Concept Builder (INTERNAL ONLY)
#  Page 1: the annotated plan (browser-composited image) + project
#  summary. One spec sheet per tank. Last page: project totals.
#  Every number is recomputed server-side by calc_site_concept() from
#  the tank INPUTS — the browser supplies only the plan image.
# ══════════════════════════════════════════════════════════════════
_SITE_CONCEPT_DISCLAIMER_TEXT = (
    "DISCLAIMER: This is a CONCEPTUAL ESTIMATE for internal estimating only and is not a stamped "
    "engineering design. The plan image is a backdrop positioned by hand over a raster copy of the "
    "plan and is NOT TO SCALE FOR MEASUREMENT. All quantities are computed from the AquaCell crate "
    "layout entered and the stone/fabric inputs listed on each sheet, not measured from the image. "
    "Excavation is the stone envelope (tank offset by the perimeter stone width) with vertical sides; "
    "it does NOT include OSHA sloping, benching, shoring, or over-excavation. Stone quantities include "
    "a 10% allowance at 100 lb/cf. A project-specific takeoff (CAD / Bluebeam) is the source of truth. "
    "FINAL LAYOUTS, CAPACITIES, AND INSTALLATION DEPTHS MUST BE CONFIRMED BY A LICENSED PROFESSIONAL "
    "ENGINEER."
)
# No bold lines here (originally because wrapping measured regular weight; it now
# measures bold, so this is a style choice). Emphasis is carried by the caps.
_SITE_CONCEPT_BOLD_TRIGGERS = ()


def _scb_union_edges(rects):
    """Outline segments (x0, y0, x1, y1) of a union of axis-aligned rects,
    so a notched tank or merged excavation draws as one outline. Same
    scanline as _scb_rect_union()."""
    ys = sorted({round(v, 9) for r in rects for v in (r[1], r[3])})
    bands = []
    for y0, y1 in zip(ys, ys[1:]):
        if y1 - y0 <= _SCB_TOL:
            continue
        mid = (y0 + y1) / 2.0
        bands.append((y0, y1, _scb_merge_intervals([(r[0], r[2]) for r in rects if r[1] < mid < r[3]])))
    segs = []
    for y0, y1, ivs in bands:
        for a, b in ivs:
            segs.append((a, y0, a, y1))
            segs.append((b, y0, b, y1))
    padded = [(None, ys[0] if ys else 0, [])] + bands + [(ys[-1] if ys else 0, None, [])]
    for lower, upper in zip(padded, padded[1:]):
        y = upper[0] if upper[0] is not None else lower[1]
        A, B = lower[2], upper[2]
        xs = sorted({v for iv in A + B for v in iv})
        for x0, x1 in zip(xs, xs[1:]):
            mid = (x0 + x1) / 2.0
            in_a = any(a < mid < b for a, b in A)
            in_b = any(a < mid < b for a, b in B)
            if in_a != in_b:
                segs.append((x0, y, x1, y))
    return segs


def _scb_pdf_header(c, subtitle, generated_str, project_name):
    band_h = 64
    c.setFillColor(NAVY)
    c.rect(0, PH - band_h, PW, band_h, fill=1, stroke=0)
    logo_path = os.path.join(app.static_folder, 'Wavin logo white.png')
    if os.path.exists(logo_path):
        try:
            c.drawImage(ImageReader(logo_path), LM, PH - band_h + 8, width=160, height=46,
                        preserveAspectRatio=True, mask='auto')
        except Exception:
            pass
    c.setFillColor(WHITE)
    c.setFont(_F_HEAD, 14)
    c.drawRightString(PW - RM, PH - 24, 'AquaCell® Design Verification Dashboard')
    c.setFont(_F_REG, 9)
    c.setFillColor(colors.HexColor('#93c5fd'))
    c.drawRightString(PW - RM, PH - 37, subtitle)
    c.setFont(_F_REG, 7)
    c.setFillColor(colors.HexColor('#94a3b8'))
    c.drawRightString(PW - RM, PH - 50, generated_str)
    y = PH - band_h - 10
    if project_name:
        c.setFillColor(GRAY)
        c.setFont(_F_BOLD, 9)
        c.drawString(LM, y, _scb_fit_text(c, f'Project: {project_name}', _F_BOLD, 9, CW))
        y -= 15
    return y


def _scb_pdf_footer(c, page_num, total_pages, project_name, generated_str):
    c.setFillColor(NAVY)
    c.rect(0, 0, PW, 30, fill=1, stroke=0)
    c.setFillColor(WHITE)
    c.setFont(_F_REG, 6.5)
    left = 'AquaCell Site Concept Builder — Conceptual Estimate (internal)'
    if project_name:
        left += f'  |  {project_name}'
    c.drawString(LM, 10, _scb_fit_text(c, left + f'  |  {generated_str}', _F_REG, 6.5, CW - 70))
    c.setFont(_F_BOLD, 6.5)
    c.drawRightString(PW - RM, 10, f'Page {page_num} of {total_pages}')


def _scb_fit_text(c, text, font, size, max_w):
    """Truncate with an ellipsis so user-entered labels never overrun."""
    text = str(text)
    if c.stringWidth(text, font, size) <= max_w:
        return text
    while text and c.stringWidth(text + '...', font, size) > max_w:
        text = text[:-1]
    return text + '...'


def _scb_kv(c, x, y, w, label, value, shade=False, bold_row=False):
    """Label / value row in a column of width w. Returns y below."""
    rh = 13
    if shade or bold_row:
        c.setFillColor(LTBLUE if bold_row else LGRAY)
        c.rect(x, y - rh + 3, w, rh, fill=1, stroke=0)
    c.setFillColor(BLUE if bold_row else GRAY)
    c.setFont(_F_BOLD if bold_row else _F_REG, 7.5)
    c.drawString(x + 5, y - 3, label)
    c.setFillColor(BLUE if bold_row else BLACK)
    c.setFont(_F_BOLD, 7.5)
    c.drawRightString(x + w - 5, y - 3, str(value))
    c.setStrokeColor(MGRAY)
    c.setLineWidth(0.25)
    c.line(x, y - rh + 3, x + w, y - rh + 3)
    return y - rh


def _scb_col_header(c, x, y, w, title):
    band_h = 16
    c.setFillColor(NAVY)
    c.rect(x, y - band_h + 4, w, band_h, fill=1, stroke=0)
    c.setFillColor(WHITE)
    c.setFont(_F_BOLD, 8.5)
    c.drawString(x + 6, y - band_h + 8, title)
    return y - band_h - 2


def _scb_n(v, dec=0):
    return f'{v:,.{dec}f}'


def _scb_waste_note(pcts):
    """'incl. 20% waste' — or a range when tanks use different fabric
    waste percentages (the project total mixes them)."""
    def f(v):
        return f'{v:g}'
    if len(pcts) == 1:
        return f'incl. {f(pcts[0])}% waste'
    return f'incl. {f(pcts[0])}-{f(pcts[-1])}% waste (varies by tank)'


def _draw_scb_tank_plan(c, x0, y0, w, h, r):
    """Plan-view schematic of one tank (unrotated: crate long axis runs
    down the page). Excavation outline, crates, overall dimensions."""
    c.setFillColor(WHITE)
    c.setStrokeColor(MGRAY)
    c.setLineWidth(0.5)
    c.rect(x0, y0, w, h, fill=1, stroke=1)

    ex = r['excavation_rects_ft']
    tk = r['tank_rects_ft']
    min_x = min(q[0] for q in ex)
    min_y = min(q[1] for q in ex)
    max_x = max(q[2] for q in ex)
    max_y = max(q[3] for q in ex)
    span_x = max(max_x - min_x, 1e-6)
    span_y = max(max_y - min_y, 1e-6)
    pad_l, pad_r, pad_t, pad_b = 46, 16, 28, 18
    s = min((w - pad_l - pad_r) / span_x, (h - pad_t - pad_b) / span_y)
    ox = x0 + pad_l + ((w - pad_l - pad_r) - span_x * s) / 2.0
    oy_top = y0 + h - pad_t - ((h - pad_t - pad_b) - span_y * s) / 2.0

    def X(v):
        return ox + (v - min_x) * s

    def Y(v):  # tank y runs DOWN the length; PDF y runs up
        return oy_top - (v - min_y) * s

    # Excavation fill + dashed outline
    c.setFillColor(colors.HexColor('#fdecd8'))
    for q in ex:
        c.rect(X(q[0]), Y(q[3]), (q[2] - q[0]) * s, (q[3] - q[1]) * s, fill=1, stroke=0)
    c.setStrokeColor(colors.HexColor('#b45309'))
    c.setLineWidth(0.8)
    c.setDash(4, 3)
    for sx0, sy0, sx1, sy1 in _scb_union_edges(ex):
        c.line(X(sx0), Y(sy0), X(sx1), Y(sy1))
    c.setDash()

    # Tank fill, crate grid, outline
    c.setFillColor(colors.HexColor('#c7d2fe'))
    for q in tk:
        c.rect(X(q[0]), Y(q[3]), (q[2] - q[0]) * s, (q[3] - q[1]) * s, fill=1, stroke=0)
    if MODULE_WID * s >= 2.5:
        c.setStrokeColor(colors.HexColor('#6366f1'))
        c.setLineWidth(0.25)
        for q in tk:
            n = int(round((q[2] - q[0]) / MODULE_WID))
            for k in range(n + 1):
                gx = X(q[0] + k * MODULE_WID)
                c.line(gx, Y(q[1]), gx, Y(q[3]))
            c.line(X(q[0]), Y(q[1]), X(q[2]), Y(q[1]))
            c.line(X(q[0]), Y(q[3]), X(q[2]), Y(q[3]))
    c.setStrokeColor(BLUE)
    c.setLineWidth(1.4)
    for sx0, sy0, sx1, sy1 in _scb_union_edges(tk):
        c.line(X(sx0), Y(sy0), X(sx1), Y(sy1))

    # Voids/obstructions — outline + diagonal cross, matching the DXF
    # export's AQUACELL-VOID convention (and the canvas's own red hatch),
    # so the obstruction reads the same way across every output.
    if r.get('voids_ft'):
        c.setStrokeColor(colors.HexColor('#dc2626'))
        c.setLineWidth(1.0)
        for q in r['voids_ft']:
            c.rect(X(q[0]), Y(q[3]), (q[2] - q[0]) * s, (q[3] - q[1]) * s, fill=0, stroke=1)
            c.line(X(q[0]), Y(q[1]), X(q[2]), Y(q[3]))
            c.line(X(q[0]), Y(q[3]), X(q[2]), Y(q[1]))

    # Overall tank dimensions (bounding): width above, length at left.
    bw, bl = r['bounding_width_ft'], r['bounding_length_ft']
    c.setStrokeColor(GRAY)
    c.setFillColor(GRAY)
    c.setLineWidth(0.5)
    ty = Y(min_y) + 10
    c.line(X(0), ty, X(bw), ty)
    c.line(X(0), ty - 3, X(0), ty + 3)
    c.line(X(bw), ty - 3, X(bw), ty + 3)
    c.setFont(_F_BOLD, 7)
    c.drawCentredString((X(0) + X(bw)) / 2.0, ty + 3,
                        f"{_scb_n(bw, 2)} ft ({r['bounding_width_crates']} crates)")
    lx = X(min_x) - 10
    c.line(lx, Y(0), lx, Y(bl))
    c.line(lx - 3, Y(0), lx + 3, Y(0))
    c.line(lx - 3, Y(bl), lx + 3, Y(bl))
    c.saveState()
    c.translate(lx - 3, (Y(0) + Y(bl)) / 2.0)
    c.rotate(90)
    c.drawCentredString(0, 0, f"{_scb_n(bl, 2)} ft ({r['bounding_length_crates']} crates)")
    c.restoreState()

    c.setFont(_F_REG, 6.5)
    c.setFillColor(GRAY)
    c.drawString(x0 + 6, y0 + 5, 'Plan view, not to scale. Shaded = crates (long axis runs down the '
                 'length); dashed = excavation (tank + perimeter stone).')


def build_site_concept_pdf(image_data_url, inputs, results, project_name=None):
    """results = calc_site_concept(inputs). Returns a BytesIO at 0."""
    import base64 as _b64
    buffer = io.BytesIO()
    c = _FootnoteCanvas(buffer, pagesize=letter, on_bar=True,
                        footnote=_sc_extended_footnote((inputs or {}).get('tanks')))
    generated_str = datetime.datetime.now().strftime('%m/%d/%Y %I:%M %p')
    tanks = results['tanks']
    tot = results['totals']
    total_pages = 1 + len(tanks) + 1
    half = (CW - 12) / 2.0
    xl, xr = LM, LM + half + 12

    # ── PAGE 1: plan + summary ──────────────────────────────────────
    y = _scb_pdf_header(c, 'Site Concept Builder — Conceptual Estimate', generated_str, project_name)
    y = _section_header(c, y, 'PROJECT SUMMARY')
    ly = _scb_kv(c, xl, y, half, 'Tanks', tot['tank_count'])
    ly = _scb_kv(c, xl, ly, half, 'Total Crates (all layers)', _scb_n(tot['num_crates']), shade=True)
    ly = _scb_kv(c, xl, ly, half, 'Tank Footprint (all tanks)', f"{_scb_n(tot['tank_footprint_sf'], 1)} sf")
    ry = _scb_kv(c, xr, y, half, 'Total Storage', f"{_scb_n(tot['total_storage_cf'], 1)} cf", bold_row=True)
    ry = _scb_kv(c, xr, ry, half, 'Excavation', f"{_scb_n(tot['excavation_vol_cy'], 1)} cy", shade=True)
    ry = _scb_kv(c, xr, ry, half, f"Stone (incl. {tot['stone_overage_pct']:g}% overage)",
                 f"{_scb_n(tot['stone_yd3'], 1)} yd³ ({_scb_n(tot['stone_tons'], 1)} tons)")
    y = min(ly, ry) - 8

    bar_h = 16
    c.setFillColor(BLUE)
    c.rect(LM, y - bar_h, CW, bar_h, fill=1, stroke=0)
    c.setFillColor(WHITE)
    c.setFont(_F_HEAD, 9)
    c.drawString(LM + 8, y - bar_h + 4, 'SITE PLAN — AQUACELL TANKS AS PLACED (NOT TO SCALE FOR MEASUREMENT)')
    box_top = y - bar_h
    disc_h = _disclaimer_box_height(_SITE_CONCEPT_DISCLAIMER_TEXT)
    box_bottom = 36 + disc_h + 8
    box_h = box_top - box_bottom
    c.setFillColor(WHITE)
    c.setStrokeColor(MGRAY)
    c.setLineWidth(0.5)
    c.rect(LM, box_bottom, CW, box_h, fill=1, stroke=1)
    try:
        raw = image_data_url.split(',', 1)[1] if ',' in image_data_url else image_data_url
        img_reader = ImageReader(io.BytesIO(_b64.b64decode(raw)))
        iw, ih = img_reader.getSize()
        aw, ah = CW - 12, box_h - 12
        if iw > 0 and ih > 0 and aw > 0 and ah > 0:
            sc = min(aw / iw, ah / ih)
            c.drawImage(img_reader, LM + 6 + (aw - iw * sc) / 2.0, box_bottom + 6 + (ah - ih * sc) / 2.0,
                        width=iw * sc, height=ih * sc, preserveAspectRatio=True, mask=None)
    except Exception as exc:
        c.setFillColor(RED)
        c.setFont(_F_BOLD, 10)
        c.drawString(LM + 12, box_bottom + box_h / 2.0, f'Plan image could not be embedded: {exc}')
    _draw_disclaimer_block(c, 36, disclaimer_lines_raw=_SITE_CONCEPT_DISCLAIMER_TEXT,
                           bold_triggers=_SITE_CONCEPT_BOLD_TRIGGERS)
    _scb_pdf_footer(c, 1, total_pages, project_name, generated_str)
    c.showPage()

    # ── ONE SPEC SHEET PER TANK ─────────────────────────────────────
    for i, r in enumerate(tanks):
        page = 2 + i
        y = _scb_pdf_header(c, 'Site Concept Builder — Tank Spec Sheet', generated_str, project_name)
        cfg = 'SC — Standard' if r['config'] == 'SC' else 'EX — Extra Strong'
        title = f"TANK {i + 1} OF {len(tanks)}: {r['label']}  |  AquaCell {cfg}  |  {r['layers']} LAYER{'S' if r['layers'] > 1 else ''}"
        y = _section_header(c, y, _scb_fit_text(c, title, _F_BOLD, 8.5, CW - 12))

        plan_h = 200
        _draw_scb_tank_plan(c, LM, y - plan_h, CW, plan_h, r)
        y -= plan_h + 10

        if r.get('warnings'):
            c.setFillColor(AMBER)
            c.setFont(_F_BOLD, 7)
            for w in r['warnings']:
                c.drawString(LM, y, _scb_fit_text(c, 'NOTE: ' + w, _F_BOLD, 7, CW))
                y -= 10
            y -= 2

        ly = _scb_col_header(c, xl, y, half, 'DIMENSIONS')
        ly = _scb_kv(c, xl, ly, half, 'Tank Width × Length (bounding)',
                     f"{_scb_n(r['bounding_width_ft'], 2)} × {_scb_n(r['bounding_length_ft'], 2)} ft")
        ly = _scb_kv(c, xl, ly, half, 'Crates Wide × Rows Long',
                     f"{r['bounding_width_crates']} × {r['bounding_length_crates']}", shade=True)
        ly = _scb_kv(c, xl, ly, half, 'Tank Height', f"{_scb_n(r['tank_height_ft'], 2)} ft")
        ly = _scb_kv(c, xl, ly, half, 'Total System Depth (base+tank+cover)', f"{_scb_n(r['total_system_depth_ft'], 2)} ft", shade=True)
        ly = _scb_kv(c, xl, ly, half, 'Tank Footprint', f"{_scb_n(r['tank_footprint_sf'], 1)} sf")
        ly = _scb_kv(c, xl, ly, half, 'Tank Perimeter', f"{_scb_n(r['tank_perimeter_ft'], 1)} ft", shade=True)
        ly = _scb_kv(c, xl, ly, half, 'Fill Efficiency (vs. bounding box)', f"{_scb_n(r['fill_efficiency_pct'], 1)}%")
        ly = _scb_kv(c, xl, ly, half, 'Crates / Layer  ·  Total', f"{_scb_n(r['crates_layer'])}  ·  {_scb_n(r['num_crates'])}", shade=True)

        ry = _scb_col_header(c, xr, y, half, 'EXCAVATION')
        ry = _scb_kv(c, xr, ry, half, 'Perimeter Stone Width', f"{_scb_n(r['perimeter_stone_width_ft'], 2)} ft")
        ry = _scb_kv(c, xr, ry, half, 'Excavation Area', f"{_scb_n(r['excavation_area_sf'], 1)} sf", shade=True)
        ry = _scb_kv(c, xr, ry, half, 'Excavation Perimeter', f"{_scb_n(r['excavation_perimeter_ft'], 1)} ft")
        ry = _scb_kv(c, xr, ry, half, 'Excavation Extents',
                     f"{_scb_n(r['excavation_bbox_width_ft'], 2)} × {_scb_n(r['excavation_bbox_length_ft'], 2)} ft", shade=True)
        ry = _scb_kv(c, xr, ry, half, 'Excavation Volume (vertical sides)', f"{_scb_n(r['excavation_vol_cy'], 1)} cy")
        ry = _scb_kv(c, xr, ry, half, '', f"({_scb_n(r['excavation_vol_cf'])} cf)", shade=True)
        y = min(ly, ry) - 8

        def _inc(flag):
            return '' if flag else '  (excluded)'
        ly = _scb_col_header(c, xl, y, half, 'STORAGE')
        ly = _scb_kv(c, xl, ly, half, 'Tank Storage', f"{_scb_n(r['tank_storage_cf'], 1)} cf")
        ly = _scb_kv(c, xl, ly, half, 'Cover Stone (net)' + _inc(r['stone_top_included']), f"{_scb_n(r['stone_top_net_cf'], 1)} cf", shade=True)
        ly = _scb_kv(c, xl, ly, half, 'Perimeter Stone (net)' + _inc(r['stone_perim_included']), f"{_scb_n(r['stone_perim_net_cf'], 1)} cf")
        ly = _scb_kv(c, xl, ly, half, 'Base Stone (net)' + _inc(r['stone_base_included']), f"{_scb_n(r['stone_base_net_cf'], 1)} cf", shade=True)
        ly = _scb_kv(c, xl, ly, half, 'Stone Storage', f"{_scb_n(r['stone_storage_cf'], 1)} cf")
        ly = _scb_kv(c, xl, ly, half, 'TOTAL STORAGE', f"{_scb_n(r['total_storage_cf'], 1)} cf", bold_row=True)

        ry = _scb_col_header(c, xr, y, half, 'STONE & FABRIC')
        ry = _scb_kv(c, xr, ry, half, 'Cover / Base Stone Depth', f"{_scb_n(r['cover_stone_ft'], 3)} / {_scb_n(r['base_stone_ft'], 3)} ft")
        ry = _scb_kv(c, xr, ry, half, 'Stone Void Ratio', f"{_scb_n(r['stone_void'] * 100, 1)}%", shade=True)
        waste = f"incl. {r['geo_waste_pct']:g}% waste"
        ry = _scb_kv(c, xr, ry, half, f"Stone Quantity (incl. {r['stone_overage_pct']:g}% overage)",
                     f"{_scb_n(r['stone_yd3'], 1)} yd³  ({_scb_n(r['stone_tons'], 1)} tons)")
        ry = _scb_kv(c, xr, ry, half, f'Geotextile — Tank ({waste})', f"{_scb_n(r['geotextile_tank_sf'], 1)} sf", shade=True)
        ry = _scb_kv(c, xr, ry, half, f'Geotextile — Stone Envelope ({waste})', f"{_scb_n(r['geotextile_stone_sf'], 1)} sf")
        ry = _scb_kv(c, xr, ry, half, f'Geotextile — Total ({waste})',
                     f"{_scb_n(r['geotextile_total_sf'], 1)} sf", shade=True)
        y = min(ly, ry) - 8

        y = _section_header(c, y, 'MATERIALS')
        y = _scb_bom_table(c, y, r['bom'], r['config'])
        y = _scb_contingency_note(c, y, r['contingency_recommended'], 'this tank')
        _scb_pdf_footer(c, page, total_pages, project_name, generated_str)
        c.showPage()

    # ── PROJECT TOTALS ──────────────────────────────────────────────
    y = _scb_pdf_header(c, 'Site Concept Builder — Project Totals', generated_str, project_name)
    y = _section_header(c, y, f"TANKS ({tot['tank_count']})")
    cols = [('Tank', LM + 5, 150, 'left'), ('Config', LM + 160, 50, 'left'),
            ('W × L (ft)', LM + 210, 90, 'right'), ('Crates', LM + 300, 50, 'right'),
            ('Storage (cf)', LM + 350, 70, 'right'), ('Excav. (cy)', LM + 420, 45, 'right'),
            ('Stone (tons)', LM + 465, 52, 'right')]
    y = _table_header(c, y, cols)
    for i, r in enumerate(tanks):
        vals = [_scb_fit_text(c, r['label'], _F_REG, 7.5, 150), f"{r['config']} / {r['layers']}L",
                f"{_scb_n(r['bounding_width_ft'], 1)} × {_scb_n(r['bounding_length_ft'], 1)}",
                _scb_n(r['num_crates']), _scb_n(r['total_storage_cf'], 1),
                _scb_n(r['excavation_vol_cy'], 1), _scb_n(r['stone_tons'], 1)]
        y = _table_row(c, y, [(v, x, w, a, False, None) for v, (_, x, w, a) in zip(vals, cols)], shade=(i % 2 == 1))
    tvals = ['TOTAL', '', '', _scb_n(tot['num_crates']), _scb_n(tot['total_storage_cf'], 1),
             _scb_n(tot['excavation_vol_cy'], 1), _scb_n(tot['stone_tons'], 1)]
    y = _table_total_row(c, y, [(v, x, w, a) for v, (_, x, w, a) in zip(tvals, cols)], LTBLUE, BLUE)
    y -= 10

    y = _section_header(c, y, 'PROJECT MATERIALS')
    y = _scb_bom_table(c, y, tot['bom'], 'SC' if any(r['config'] == 'SC' for r in tanks) else 'EX')
    y = _kv_row(c, y, f"Stone (all tanks) — incl. {tot['stone_overage_pct']:g}% overage",
                f"{_scb_n(tot['stone_yd3'], 1)} yd³  ({_scb_n(tot['stone_tons'], 1)} tons)")
    y = _kv_row(c, y, f"Geotextile (all tanks) — {_scb_waste_note(tot['geo_waste_pcts'])}",
                f"{_scb_n(tot['geotextile_total_sf'], 1)} sf", shade=True)
    y = _kv_row(c, y, 'Excavation (all tanks, vertical sides) — net, no overage',
                f"{_scb_n(tot['excavation_vol_cy'], 1)} cy")
    y = _highlight_row(c, y - 2, 'TOTAL STORAGE (all tanks) — net, no waste/overage',
                       f"{_scb_n(tot['total_storage_cf'], 1)} cf")
    y -= 10
    _scb_contingency_note(c, y, tot['contingency_recommended'], 'project, combined base units')

    _draw_disclaimer_block(c, 36, disclaimer_lines_raw=_SITE_CONCEPT_DISCLAIMER_TEXT,
                           bold_triggers=_SITE_CONCEPT_BOLD_TRIGGERS)
    _scb_pdf_footer(c, total_pages, total_pages, project_name, generated_str)
    c.showPage()
    c.save()
    buffer.seek(0)
    return buffer


def _scb_bom_table(c, y, bom, config):
    """Crate / plate / accessory table (qty, pallets, weight). Bottom
    plates are omitted for an EX-only table (EX uses none)."""
    cols = [('Item', LM + 5, 220, 'left'), ('Qty', LM + 230, 80, 'right'),
            ('Pallets', LM + 320, 80, 'right'), ('Weight (lbs)', LM + 410, 107, 'right')]
    y = _table_header(c, y, cols)
    items = [('Base Units', 'base_units'), ('Side Plates', 'side_plates')]
    if config == 'SC' or bom['bottom_plates']['qty'] > 0:
        items.append(('Bottom Plates', 'bottom_plates'))
    for label, key in (('Pipe Connectors', 'pipe_connectors'), ('12" Top Adapters', 'top_adapters_12'),
                       ('16" Top Adapters', 'top_adapters_16')):
        if bom[key]['qty'] > 0:
            items.append((label, key))
    for i, (label, key) in enumerate(items):
        b = bom[key]
        vals = [label, _scb_n(b['qty']), _scb_n(b['pallets']), _scb_n(b['weight_lbs'], 1)]
        y = _table_row(c, y, [(v, x, w, a, False, None) for v, (_, x, w, a) in zip(vals, cols)], shade=(i % 2 == 1))
    total_p = sum(v['pallets'] for v in bom.values())
    total_w = sum(v['weight_lbs'] for v in bom.values())
    y = _table_total_row(c, y, [('TOTAL (excludes recommended contingency)', LM + 5, 220, 'left'),
                                (_scb_n(total_p), LM + 320, 80, 'right'),
                                (_scb_n(total_w, 1), LM + 410, 107, 'right')], LGRAY, NAVY)
    return y - 6


def _scb_contingency_note(c, y, cont, scope):
    """Amber note for the RECOMMENDED contingency — deliberately outside
    the materials table and every total. Returns y below."""
    h = 30
    c.setFillColor(LTAMB)
    c.setStrokeColor(AMBER)
    c.setLineWidth(0.6)
    c.rect(LM, y - h + 4, CW, h, fill=1, stroke=1)
    c.setFillColor(AMBER)
    c.setFont(_F_BOLD, 8)
    c.drawString(LM + 6, y - 7,
                 f"RECOMMENDED CONTINGENCY ({scope}): {_scb_n(cont['qty'])} base units "
                 f"(~{_scb_n(cont['weight_lbs'], 1)} lbs) \u2014 recommended amount only")
    c.setFont(_F_REG, 7)
    c.setFillColor(BLACK)
    c.drawString(LM + 6, y - 19,
                 'Rounds base units up to the next full pallet of 56. NOT included in the quantities or totals above; '
                 'final contingency is set on the priced quote.')
    return y - h - 4


# ══════════════════════════════════════════════════════════════════
#  DESIGN VERIFICATION DASHBOARD — PT-ROW™ Transparent Sizing Calculator
#
#  Shows the engineer four independent sizing methods side by side rather
#  than a single black-box number, per James's explicit direction: no
#  auto-jurisdiction toggle, no method forced as "controlling" — the
#  engineer picks which governs. Each method computes only from the
#  inputs it needs; missing inputs mark that method unavailable rather
#  than blocking the whole calculation, since a user may only have a
#  flow figure or only a volume figure on hand.
#
#  v1 geometry (Filter Area-Based method + fabric takeoff) covers Offset
#  (Side-Car) and Inline layouts — AQ-100-25.3 wraps the entire PT-ROW row
#  (bottom + both long sides up to the top deck + back-end overlap) as one
#  universal procedure regardless of row position, so Inline reuses the
#  same per-row formula as Offset (confirmed with James, 2026-09-01).
#  Header Row/3-Stack geometry has not been provided — do not fabricate
#  geometry for those; see spec Section 7/8.
# ══════════════════════════════════════════════════════════════════
_PT_ROW_FLOW_COEFF = 0.464   # CFS per crate — Wavin PT-ROW™ Sizing Guidance
_PT_ROW_NET_STORAGE_CF = {   # ft3 per module, flat (not layer-dependent)
    # SC: AQ-200-01 Rev 4 "AquaCell Crate With Bottom Plate (1st Layer Only)," SC-1 row.
    # EX: AQ-200-01 Rev 4 "AquaCell Crate + (2 Base Units)," EX-1 row (same no-side-plate,
    # single-layer basis as SC).
    'SC': 10.25,
    'EX': 10.83,
}
_PT_ROW_WOVEN_LAYERS_DEFAULT = 1   # AQ-100-25.3 typical installation — single woven layer wraps the
                                    # forebay; a second layer is project-specific (e.g. some OEPA-based
                                    # treatment-flow sizing calls for two) and selectable in the UI.

# Wrap extension each end, per AQ-100-25.3 note 1.2: 18"/36"/48" for 1/2/3-layer
# stacks. Mirrors ptrWrapExtDefault() in design_tools.html so a payload that
# omits wrap_extension_ft (e.g. a direct API call) gets the same default the
# UI would have sent.
_PT_ROW_WRAP_EXT_DEFAULTS_FT = {1: 1.5, 2: 3.0}

# PT-ROW woven fabric is not installed in stacks/sections taller than 3 layers
# (48" max wrap height — SC-3 = 4.02 ft, EX-3 = 4.53 ft). Confirmed with James,
# 2026-09-01: this is an installation limit, not just an unverified extension
# value — Filter Area-Based sizing and fabric takeoff are unavailable above it.
_PT_ROW_MAX_FABRIC_LAYERS = 3
_PT_ROW_MAX_LAYERS_NOTE = (
    'PT-ROW woven fabric is not installed in stacks/sections taller than 3 layers '
    '(48" max wrap height — SC-3 = 4.02 ft, EX-3 = 4.53 ft). Reduce Number of Layers '
    'to 3 or fewer to compute this method.'
)


def _pt_row_wrap_ext_default(layers):
    return _PT_ROW_WRAP_EXT_DEFAULTS_FT.get(layers, 4.0)

_PT_ROW_REFERENCE_NOTES = [
    'Woven geotextile only within the PT-ROW forebay wrap — non-woven is not permitted here '
    '(non-woven wraps the main storage system only).',
    'AQ-100-25.3 typical installation uses one layer of woven geotextile under the row over '
    'supporting stone, fully enclosing it. A second layer may be required by project-specific '
    'treatment-flow sizing (e.g. some OEPA-based methods) — select Woven Fabric Layers accordingly.',
    'Minimum access structures: one at inlet/diversion, one at downstream end; additional access '
    'required for rows exceeding 300 ft. Minimum 12" diameter openings.',
    'Aggregate must be non-angular and clean, free of fines, to prevent fabric damage.',
    'Adjacent PT-ROW rows share one wrap, not one wrap each: the bottom extends across all rows '
    '(Fabric Width = # of PT Rows × crate width + wrap-up on both sides) and only the two outer '
    'long sides come up to the top deck — interior row-to-row boundaries aren\'t exposed edges. '
    'Total Woven Fabric = Fabric per Layer × Woven Layers (# of PT Rows is already inside Fabric Width).',
    'PT-ROW woven fabric is not installed in stacks/sections taller than 3 layers (48" max wrap '
    'height — SC-3 = 4.02 ft, EX-3 = 4.53 ft); Filter Area-Based sizing and fabric takeoff are '
    'unavailable above 3 layers.',
    'Final row length, width, and height are determined by the Engineer of Record — this tool '
    'supports sizing, it does not replace EOR judgment.',
]

_PT_ROW_DISCLAIMER_TEXT = (
    "DISCLAIMER: This tool shows four independent PT-ROW pretreatment sizing methods side by side "
    "so the Engineer of Record can see the math behind each and select which governs for their "
    "jurisdiction — no method is auto-selected as controlling. It does not replace the embedded "
    "PT-ROW logic in the Single/Multi-Tank calculators, verify the governing method's basis and "
    "applicable code reference before use. Filter Area-Based sizing and fabric takeoff geometry "
    "shown here cover Offset (Side-Car) and Inline layouts only; Header Row and 3-Stack layouts are "
    "not yet supported. THE ENGINEER OF RECORD IS SOLELY RESPONSIBLE FOR SELECTING THE GOVERNING SIZING "
    "METHOD AND VERIFYING FINAL ROW LENGTH, WIDTH, AND HEIGHT against project-specific hydrology, "
    "jurisdictional requirements, and AQ-400-01."
)
_PT_ROW_BOLD_TRIGGERS = ('THE ENGINEER OF RECORD',)


def calc_pt_row(payload):
    config       = payload.get('config', 'SC')
    if config not in ('SC', 'EX'):
        config = 'SC'
    layers       = int(float(payload.get('layers', 1) or 1))
    layout       = payload.get('layout', 'offset')
    if layout not in ('offset', 'header_row', 'inline', '3_stack'):
        layout = 'offset'
    woven_layers = int(float(payload.get('woven_layers', _PT_ROW_WOVEN_LAYERS_DEFAULT)
                              or _PT_ROW_WOVEN_LAYERS_DEFAULT))
    if woven_layers not in (1, 2):
        woven_layers = _PT_ROW_WOVEN_LAYERS_DEFAULT

    layer_heights = CONFIG_DATA[config]['layer_heights']
    layers = max(1, min(layers, len(layer_heights)))
    layer_height_ft = layer_heights[layers - 1]

    wqf_cfs           = float(payload.get('wqf_cfs', 0) or 0)
    required_volume_cf = float(payload.get('required_volume_cf', 0) or 0)
    loading_rate       = float(payload.get('loading_rate_gpm_sf', 1.0) or 1.0)
    crates_per_row      = int(float(payload.get('crates_per_row', 0) or 0))
    num_rows            = int(float(payload.get('num_rows', 0) or 0))
    _wrap_ext_default    = _pt_row_wrap_ext_default(layers)
    wrap_ext_ft          = float(payload.get('wrap_extension_ft', _wrap_ext_default) or _wrap_ext_default)
    waste_factor         = float(payload.get('waste_factor', 0.20) or 0.20)

    crate_width_ft  = MODULE_WID
    crate_length_ft = MODULE_LEN

    # ── 3.1 Flow-Based (Legacy Wavin) ───────────────────────────────
    flow_based = {'available': False, 'crates_required': None,
                  'formula': 'CEILING(WQf ÷ 0.464, 1)',
                  'basis': 'Wavin PT-ROW™ Sizing Guidance — 0.464 CFS/crate flow coefficient '
                           '(same constant used by the embedded Single/Multi-Tank PT-ROW logic).',
                  'note': None}
    if wqf_cfs > 0:
        flow_based['available'] = True
        flow_based['crates_required'] = math.ceil(wqf_cfs / _PT_ROW_FLOW_COEFF)
    else:
        flow_based['note'] = 'Enter Treatment Flow (WQf) to compute.'

    # ── 3.2 Volume-Based ─────────────────────────────────────────────
    net_storage_cf = _PT_ROW_NET_STORAGE_CF[config]
    volume_based = {'available': False, 'crates_required': None,
                     'net_storage_per_module_cf': net_storage_cf,
                     'formula': 'CEILING(Required Volume ÷ net storage per module, 1)',
                     'basis': f"AQ-200-01 Rev 4 — {config}-1 water volume at 1 layer, base "
                              f"configuration, no side plates ({net_storage_cf} ft³/module).",
                     'note': None}
    if required_volume_cf > 0:
        volume_based['available'] = True
        volume_based['crates_required'] = math.ceil(required_volume_cf / net_storage_cf)
    else:
        volume_based['note'] = 'Enter Required Pretreatment Volume to compute.'

    # ── Shared: required filter area (methods 3.3 and 3.4) ─────────
    filter_area_ok = wqf_cfs > 0 and loading_rate > 0
    required_filter_area_ft2 = (wqf_cfs * 448.8 / loading_rate) if filter_area_ok else None

    # ── 3.3 Filter Area-Based (Geometric Method) — Offset & Inline, v1 ──
    filter_area_based = {'available': False, 'required_filter_area_ft2': None,
                          'effective_filter_area_per_crate_ft2': None,
                          'crates_required_estimate': None,
                          'provided_filter_area_ft2': None, 'area_margin_ft2': None, 'status': None,
                          'formula': 'Required area = (WQf × 448.8) ÷ Loading Rate; '
                                     'crates = CEILING(required area ÷ area per crate, 1)',
                          'basis': 'AQ-400-01 §3.1–3.3 — filter area sized to pass WQf at the '
                                   'selected loading rate (default 1.0 gpm/ft²); all woven fabric '
                                   'surfaces in contact with aggregate count (bottom + two long '
                                   'sidewalls). Offset (Side-Car) and Inline geometry — AQ-100-25.3 '
                                   'wraps the entire row the same way regardless of position. Estimate '
                                   'assumes a single-row-wide configuration; Provided Filter Area below '
                                   'accounts for the actual # of PT Rows entered (rows share one bottom '
                                   'and only the two outer long sides are exposed once rows are adjacent).',
                          'note': None}
    if layout not in ('offset', 'inline'):
        filter_area_based['note'] = 'Filter Area-Based sizing is only available for Offset (Side-Car) and Inline layouts in v1.'
    elif layers > _PT_ROW_MAX_FABRIC_LAYERS:
        filter_area_based['note'] = _PT_ROW_MAX_LAYERS_NOTE
    elif not filter_area_ok:
        filter_area_based['note'] = 'Enter Treatment Flow (WQf) and Loading Rate to compute.'
    else:
        # Single-row-wide canonical estimate — doesn't assume how many rows wide
        # the actual installation will be.
        effective_filter_width_ft = crate_width_ft + 2 * layer_height_ft
        effective_filter_area_per_crate = crate_length_ft * effective_filter_width_ft
        filter_area_based['available'] = True
        filter_area_based['required_filter_area_ft2'] = round(required_filter_area_ft2, 1)
        filter_area_based['effective_filter_area_per_crate_ft2'] = round(effective_filter_area_per_crate, 2)
        filter_area_based['crates_required_estimate'] = math.ceil(required_filter_area_ft2 / effective_filter_area_per_crate)
        if crates_per_row > 0 and num_rows > 0:
            # Adjacent rows share one bottom (spans num_rows × crate_width) and
            # expose only the two outer long sides — not 2 sides per row — per
            # AQ-100-25.3's "wrapped around entire PT-ROW (single/multi-row)"
            # note (confirmed with James, 2026-09-01).
            provided_filter_width_ft = num_rows * crate_width_ft + 2 * layer_height_ft
            provided = crates_per_row * crate_length_ft * provided_filter_width_ft
            filter_area_based['provided_filter_area_ft2'] = round(provided, 1)
            filter_area_based['area_margin_ft2'] = round(provided - required_filter_area_ft2, 1)
            filter_area_based['status'] = 'PASS' if provided >= required_filter_area_ft2 else 'CHECK'
        else:
            filter_area_based['note'] = 'Enter Selected Crates per PT Row and # of PT Rows to check provided area against required.'

    # ── 3.4 Quick Estimate (Flat Area Method) — legacy rough estimate ──
    quick_estimate = {'available': False, 'required_filter_area_ft2': None, 'crates_estimate': None,
                       'formula': 'CEILING(((WQf × 448.8) ÷ Loading Rate) ÷ 20, 1)',
                       'basis': 'Legacy rough estimate — flat 20 sf/module approximation, not '
                                'derived from actual AquaCell crate geometry.',
                       'note': 'Rough estimate only — does not account for actual crate filter '
                               'surface geometry. Use Filter Area-Based (Geometric Method) for a '
                               'verified result.'}
    if filter_area_ok:
        quick_estimate['available'] = True
        quick_estimate['required_filter_area_ft2'] = round(required_filter_area_ft2, 1)
        quick_estimate['crates_estimate'] = math.ceil(required_filter_area_ft2 / 20.0)
    else:
        quick_estimate['note'] = 'Enter Treatment Flow (WQf) and Loading Rate to compute. ' + quick_estimate['note']

    # ── Section 4: Fabric Takeoff — Offset & Inline, v1 ─────────────
    # Adjacent PT-ROW rows share ONE "taco shell" wrap, not one wrap each:
    # the bottom extends across all rows (num_rows × crate_width) and only
    # the two outer long sides come up to the top deck — interior row-to-row
    # boundaries aren't exposed edges. Per AQ-100-25.3's "wrapped around
    # entire PT-ROW (single/multi-row)" note; confirmed with James,
    # 2026-09-01, after the first version of this treated each row as an
    # independently-wrapped 1-crate-wide channel, which overstated fabric
    # for any num_rows > 1.
    fabric_takeoff = {'available': False, 'layout': layout,
                       'fabric_width_ft': None, 'fabric_length_ft': None,
                       'fabric_per_layer_sqft': None, 'fabric_per_layer_sqyd': None,
                       'woven_layers': woven_layers, 'num_rows': num_rows,
                       'total_woven_fabric_sqft': None, 'total_woven_fabric_rounded_sqft': None,
                       'total_woven_fabric_sqyd': None, 'total_woven_fabric_rounded_sqyd': None,
                       'note': None}
    if layout not in ('offset', 'inline'):
        fabric_takeoff['note'] = 'Fabric takeoff not yet available for this configuration — drawing detail pending.'
    elif layers > _PT_ROW_MAX_FABRIC_LAYERS:
        fabric_takeoff['note'] = _PT_ROW_MAX_LAYERS_NOTE
    elif crates_per_row <= 0 or num_rows <= 0:
        fabric_takeoff['note'] = 'Enter Selected Crates per PT Row and # of PT Rows to compute fabric takeoff.'
    else:
        fabric_width_ft = num_rows * crate_width_ft + 2 * layer_height_ft + 2 * wrap_ext_ft
        fabric_length_ft = crates_per_row * crate_length_ft + 2 * wrap_ext_ft
        fabric_per_layer_sqft = fabric_width_ft * fabric_length_ft * (1 + waste_factor)
        total_sqft = fabric_per_layer_sqft * woven_layers
        total_sqyd = total_sqft / 9.0
        fabric_takeoff['available'] = True
        fabric_takeoff['fabric_width_ft'] = round(fabric_width_ft, 2)
        fabric_takeoff['fabric_length_ft'] = round(fabric_length_ft, 2)
        fabric_takeoff['fabric_per_layer_sqft'] = round(fabric_per_layer_sqft, 1)
        fabric_takeoff['fabric_per_layer_sqyd'] = round(fabric_per_layer_sqft / 9.0, 1)
        fabric_takeoff['total_woven_fabric_sqft'] = round(total_sqft, 1)
        fabric_takeoff['total_woven_fabric_rounded_sqft'] = math.ceil(total_sqft)
        fabric_takeoff['total_woven_fabric_sqyd'] = round(total_sqyd, 1)
        fabric_takeoff['total_woven_fabric_rounded_sqyd'] = math.ceil(total_sqyd)

    return {
        'config': config,
        'layers': layers,
        'layer_height_ft': round(layer_height_ft, 3),
        'layout': layout,
        'crates_per_row': crates_per_row,
        'num_rows': num_rows,
        'wrap_extension_ft': round(wrap_ext_ft, 2),
        'waste_factor': round(waste_factor, 2),
        'flow_based': flow_based,
        'volume_based': volume_based,
        'filter_area_based': filter_area_based,
        'quick_estimate': quick_estimate,
        'fabric_takeoff': fabric_takeoff,
        'reference_notes': _PT_ROW_REFERENCE_NOTES,
    }


_PT_ROW_LAYOUT_LABELS = {
    'offset': 'Offset (Side-Car)',
    'header_row': 'Header Row',
    'inline': 'Inline',
    '3_stack': '3-Stack',
}


def build_pt_row_pdf(inputs, results, project_name=None):
    """Single-page submittal-ready PDF for the PT-ROW Transparent Sizing Calculator."""
    buffer = io.BytesIO()
    c = canvas.Canvas(buffer, pagesize=letter)
    generated_str = datetime.datetime.now().strftime('%m/%d/%Y %I:%M %p')

    band_h = 64
    c.setFillColor(NAVY)
    c.rect(0, PH - band_h, PW, band_h, fill=1, stroke=0)
    logo_path = os.path.join(app.static_folder, 'Wavin logo white.png')
    if logo_path and os.path.exists(logo_path):
        try:
            img = ImageReader(logo_path)
            c.drawImage(img, LM, PH - band_h + 8, width=160, height=46,
                        preserveAspectRatio=True, mask='auto')
        except Exception:
            pass
    c.setFillColor(WHITE)
    c.setFont(_F_HEAD, 14)
    c.drawRightString(PW - RM, PH - 24, 'AquaCell® Design Verification Dashboard')
    c.setFont(_F_REG, 9)
    c.setFillColor(colors.HexColor('#93c5fd'))
    c.drawRightString(PW - RM, PH - 37, 'PT-ROW™ Transparent Sizing Calculator')
    c.setFont(_F_REG, 7)
    c.setFillColor(colors.HexColor('#94a3b8'))
    c.drawRightString(PW - RM, PH - 50, generated_str)

    y = PH - band_h - 10
    if project_name:
        c.setFillColor(GRAY)
        c.setFont(_F_BOLD, 9)
        c.drawString(LM, y, f'Project: {project_name}')
        y -= 16

    input_rows = [
        ('Configuration', 'SC — Standard' if results['config'] == 'SC' else 'EX — Extra Strong'),
        ('PT-ROW Layout', _PT_ROW_LAYOUT_LABELS.get(results['layout'], results['layout'])),
        ('Number of Layers', f"{results['layers']} ({results['layer_height_ft']} ft)"),
        ('Treatment Flow (WQf)', f"{inputs.get('wqf_cfs', 0)} cfs"),
        ('Required Pretreatment Volume', f"{inputs.get('required_volume_cf', 0)} ft³"),
        ('Loading Rate', f"{inputs.get('loading_rate_gpm_sf', 1.0)} gpm/ft²"),
        ('Selected Crates per PT Row', str(results['crates_per_row'] or '—')),
        ('Selected # of PT Rows', str(results['num_rows'] or '—')),
    ]
    y = _draw_section_kv(c, y, 'INPUTS', input_rows, ncols=2)

    def _m_val(m, key='crates_required', unit=' crates'):
        if not m['available']:
            return 'N/A'
        return f"{m[key]}{unit}"

    fab = results['filter_area_based']
    fab_val = 'N/A'
    if fab['available']:
        fab_val = f"{fab['crates_required_estimate']} crates est."
        if fab['status']:
            fab_val += f" — {fab['provided_filter_area_ft2']:,.0f} sf provided vs {fab['required_filter_area_ft2']:,.0f} sf req. ({fab['status']})"

    qe = results['quick_estimate']
    qe_val = f"{qe['crates_estimate']} crates (rough est.)" if qe['available'] else 'N/A'

    method_rows = [
        ('Flow-Based (Legacy Wavin)', _m_val(results['flow_based'])),
        ('Volume-Based', _m_val(results['volume_based'])),
        ('Filter Area-Based (Geometric Method)', fab_val),
        ('Quick Estimate (Flat Area Method)', qe_val),
    ]
    y = _draw_section_kv(c, y, 'SIZING METHODS — ENGINEER SELECTS GOVERNING METHOD', method_rows, ncols=1)

    ft = results['fabric_takeoff']
    if ft['available']:
        fabric_rows = [
            ('Fabric Width (spans # of PT Rows)', f"{ft['fabric_width_ft']} ft ({ft['num_rows']} rows)"),
            ('Fabric Length', f"{ft['fabric_length_ft']} ft"),
            ('Fabric per Layer', f"{ft['fabric_per_layer_sqft']} sf ({ft['fabric_per_layer_sqyd']} sy)"),
            ('Woven Layers', str(ft['woven_layers'])),
            ('Total Woven Fabric (sf)', f"{ft['total_woven_fabric_rounded_sqft']} sf (raw {ft['total_woven_fabric_sqft']})"),
            ('Total Woven Fabric (sy)', f"{ft['total_woven_fabric_rounded_sqyd']} sy (raw {ft['total_woven_fabric_sqyd']})"),
        ]
        fabric_header = f"FABRIC TAKEOFF ({_PT_ROW_LAYOUT_LABELS.get(results['layout'], results['layout']).upper()})"
        y = _draw_section_kv(c, y, fabric_header, fabric_rows, ncols=2)

    # ── Condensed reference notes (bulleted, wrapped) ───────────────
    from reportlab.pdfbase.pdfmetrics import stringWidth
    bar_h = 16
    c.setFillColor(BLUE)
    c.rect(LM, y - bar_h, CW, bar_h, fill=1, stroke=0)
    c.setFillColor(WHITE)
    c.setFont(_F_HEAD, 9)
    c.drawString(LM + 8, y - bar_h + 4, 'CONDENSED REFERENCE NOTES (SEE AQ-400-01 FOR FULL SPEC)')
    notes_top = y - bar_h
    line_h = 10
    pad = 8
    max_w = CW - pad * 2 - 10
    wrapped = []
    for note_text in results['reference_notes']:
        bullet = '• ' + note_text
        words = bullet.split()
        cur = ''
        for wd in words:
            test = (cur + ' ' + wd).strip()
            if stringWidth(test, _F_REG, 7) <= max_w:
                cur = test
            else:
                if cur:
                    wrapped.append(cur)
                cur = wd
        if cur:
            wrapped.append(cur)
    notes_h = len(wrapped) * line_h + pad * 2
    notes_bottom = notes_top - notes_h
    c.setFillColor(LGRAY)
    c.setStrokeColor(MGRAY)
    c.setLineWidth(0.5)
    c.rect(LM, notes_bottom, CW, notes_h, fill=1, stroke=1)
    ty = notes_top - pad - 6
    c.setFont(_F_REG, 7)
    c.setFillColor(BLACK)
    for line in wrapped:
        c.drawString(LM + pad, ty, line)
        ty -= line_h
    y = notes_bottom - 10

    _draw_disclaimer_block(c, 40, disclaimer_lines_raw=_PT_ROW_DISCLAIMER_TEXT,
                            bold_triggers=_PT_ROW_BOLD_TRIGGERS)

    c.showPage()
    c.save()
    buffer.seek(0)
    return buffer


# ══════════════════════════════════════════════════════════════════
#  PDF BUILDER  —  Design Verification Dashboard: Stage-Storage Report
#  Multi-page: summary + volume-curve image, then the full stage-storage
#  table (header row repeats on every page). The Stage-Storage calculator
#  runs entirely in the browser, so the browser supplies the already-
#  rendered summary rows, table rows and chart image; this builder only
#  lays them out (no engineering math is performed here).
# ══════════════════════════════════════════════════════════════════
def build_stage_storage_pdf(summary, rows, chart_data_url, project_name=None):
    """summary: list of (label, value) strings, exactly as shown on the dashboard.
    rows: list of (elev, tank, stone, total) numbers. chart_data_url: PNG data URL
    (may be empty — the chart section is then omitted). Returns a BytesIO at 0."""
    import base64 as _b64
    buffer = io.BytesIO()
    c = canvas.Canvas(buffer, pagesize=letter)
    generated_str = datetime.datetime.now().strftime('%m/%d/%Y %I:%M %p')
    BOTTOM = 40
    state = {'page': 0}

    def _header():
        state['page'] += 1
        band_h = 64
        c.setFillColor(NAVY)
        c.rect(0, PH - band_h, PW, band_h, fill=1, stroke=0)
        logo_path = os.path.join(app.static_folder, 'Wavin logo white.png')
        if os.path.exists(logo_path):
            try:
                c.drawImage(ImageReader(logo_path), LM, PH - band_h + 8, width=160, height=46,
                            preserveAspectRatio=True, mask='auto')
            except Exception:
                pass
        c.setFillColor(WHITE)
        c.setFont(_F_HEAD, 14)
        c.drawRightString(PW - RM, PH - 24, 'AquaCell® Design Verification Dashboard')
        c.setFont(_F_REG, 9)
        c.setFillColor(colors.HexColor('#93c5fd'))
        c.drawRightString(PW - RM, PH - 37, 'Stage-Storage Report')
        c.setFont(_F_REG, 7)
        c.setFillColor(colors.HexColor('#94a3b8'))
        c.drawRightString(PW - RM, PH - 50, generated_str)
        y = PH - band_h - 10
        if project_name:
            c.setFillColor(GRAY)
            c.setFont(_F_BOLD, 9)
            c.drawString(LM, y, f'Project: {project_name}')
            y -= 16
        return y

    def _bar(y, title):
        bar_h = 16
        c.setFillColor(BLUE)
        c.rect(LM, y - bar_h, CW, bar_h, fill=1, stroke=0)
        c.setFillColor(WHITE)
        c.setFont(_F_HEAD, 9)
        c.drawString(LM + 8, y - bar_h + 4, title)
        return y - bar_h

    def _fit(text, font, size, max_w):
        text = str(text)
        if c.stringWidth(text, font, size) <= max_w:
            return text
        while text and c.stringWidth(text + '...', font, size) > max_w:
            text = text[:-1]
        return text + '...'

    # ── Page 1: summary ──
    y = _header()
    y = _bar(y, 'SUMMARY')
    line_h = 13
    half = (len(summary) + 1) // 2
    body_h = half * line_h + 12
    c.setFillColor(LGRAY)
    c.setStrokeColor(MGRAY)
    c.setLineWidth(0.5)
    c.rect(LM, y - body_h, CW, body_h, fill=1, stroke=1)
    col_w = CW / 2
    for i, (lbl, val) in enumerate(summary):
        col, idx = divmod(i, half)
        x0 = LM + 10 + col * col_w
        x1 = LM + (col + 1) * col_w - 10
        ry = y - 14 - idx * line_h
        lbl_w = col_w - 20
        c.setFillColor(GRAY)
        c.setFont(_F_REG, 7.5)
        val_s = str(val)
        c.setFont(_F_BOLD, 8)
        vw = c.stringWidth(val_s, _F_BOLD, 8)
        c.setFont(_F_REG, 7.5)
        c.drawString(x0, ry, _fit(lbl, _F_REG, 7.5, max(20, lbl_w - vw - 8)))
        c.setFillColor(BLACK)
        c.setFont(_F_BOLD, 8)
        c.drawRightString(x1, ry, val_s)
    y = y - body_h - 12

    # ── Chart image ──
    if chart_data_url and ',' in chart_data_url:
        try:
            raw = _b64.b64decode(chart_data_url.split(',', 1)[1])
            img = ImageReader(io.BytesIO(raw))
            iw, ih = img.getSize()
            draw_w = CW
            draw_h = draw_w * ih / iw
            room = y - 16 - BOTTOM
            if draw_h > room:
                if room < 200:      # not enough space left — chart gets its own page
                    c.showPage()
                    y = _header()
                    room = y - 16 - BOTTOM
                if draw_h > room:
                    draw_h = room
                    draw_w = draw_h * iw / ih
            y = _bar(y, 'STAGE-STORAGE VOLUME CURVE')
            c.drawImage(img, LM + (CW - draw_w) / 2, y - draw_h - 4, width=draw_w, height=draw_h)
            y = y - draw_h - 12
        except Exception:
            pass  # unreadable image: table and summary still export

    # ── Stage-storage table (paginated, repeating header) ──
    disc_h = _disclaimer_box_height(
        "DISCLAIMER: This calculator provides preliminary, conceptual estimates only and is not a "
        "stamped engineering design. Wavin's assistance in sizing or product selection is advisory "
        "and does not constitute design responsibility or guarantee system performance. The Engineer "
        "of Record (EoR) is solely responsible for verifying all design parameters and site "
        "conditions, including hydrology, structural requirements, soils, environmental factors, and "
        "integration with the overall stormwater system. AquaCell dimensions and assumptions "
        "(including usable storage and unit base areas) follow published product data. "
        "FINAL LAYOUTS, CAPACITIES, AND INSTALLATION DEPTHS MUST BE CONFIRMED BY A LICENSED "
        "PROFESSIONAL ENGINEER using project-specific plans (grading, pipe sizes and materials, "
        "invert elevations, loading conditions, and applicable codes/standards).")
    row_h = 14
    heads = ['Elevation (ft)', 'Tank Storage (ft³)', 'Stone Storage (ft³)', 'Total Storage (ft³)']
    cw4 = CW / 4

    def _table_head(yy):
        yy = _bar(yy, 'STAGE-STORAGE TABLE')
        c.setFillColor(MGRAY)
        c.rect(LM, yy - row_h, CW, row_h, fill=1, stroke=0)
        c.setFillColor(BLACK)
        c.setFont(_F_BOLD, 8)
        for i, h in enumerate(heads):
            c.drawRightString(LM + (i + 1) * cw4 - 10, yy - row_h + 4, h)
        return yy - row_h

    if y - 16 - row_h - row_h * 3 < BOTTOM:
        c.showPage()
        y = _header()
    y = _table_head(y)
    for n, (elev, tank, stone, total) in enumerate(rows):
        if y - row_h < BOTTOM:
            c.showPage()
            y = _table_head(_header())
        if n % 2 == 1:
            c.setFillColor(LGRAY)
            c.rect(LM, y - row_h, CW, row_h, fill=1, stroke=0)
        vals = [f'{elev:,.2f}', f'{tank:,.1f}', f'{stone:,.1f}', f'{total:,.1f}']
        for i, v in enumerate(vals):
            c.setFillColor(BLACK)
            c.setFont(_F_BOLD if i == 3 else _F_REG, 8)
            c.drawRightString(LM + (i + 1) * cw4 - 10, y - row_h + 4, v)
        y -= row_h
    y -= 12

    if y - disc_h < BOTTOM:
        c.showPage()
        y = _header()
    _draw_disclaimer_block(c, BOTTOM)

    c.showPage()
    c.save()
    buffer.seek(0)
    return buffer


# ══════════════════════════════════════════════════════════════════
#  ROUTE: /design-tools  —  Design Verification Dashboard (page)
# ══════════════════════════════════════════════════════════════════
@app.route('/design-tools', methods=['GET'])
def design_tools_index():
    # pricing_enabled doubles as the internal-build flag: internal-only
    # tools (Site Concept Builder) are not rendered on the client BETA.
    return render_template('design_tools.html', pricing_enabled=PRICING_ENABLED)


# ══════════════════════════════════════════════════════════════════
#  ROUTE: /design-tools/calculate  —  JSON API called by JS.
#  Single dispatcher endpoint so future calculators (loading, min
#  cover, manhole distance, etc.) can be added without new routes —
#  just a new calc_type branch and a new calc_* function.
# ══════════════════════════════════════════════════════════════════
@app.route('/design-tools/calculate', methods=['POST'])
def design_tools_calculate():
    try:
        data      = request.get_json(force=True)
        calc_type = data.get('calc_type', '')
        payload   = data.get('inputs', {})

        if calc_type == 'buoyancy':
            result = calc_buoyancy(payload)
        elif calc_type == 'loading_truck':
            traffic_load  = payload.get('traffic_load', 'HS20')
            cover_ft      = float(payload.get('cover_ft', 0) or 0)
            config        = payload.get('config', 'SC')
            fill_pcf      = float(payload.get('fill_pcf', _LL_FILL_PCF_DEFAULT) or _LL_FILL_PCF_DEFAULT)
            if cover_ft <= 0:
                return jsonify({'error': 'Enter a valid cover depth.'}), 400
            result = calc_astm_f2787_truck(traffic_load, cover_ft, config, fill_pcf)
            if result is None:
                return jsonify({'error': 'Enter a valid cover depth.'}), 400
        elif calc_type == 'loading_outrigger':
            total_weight_lbs = float(payload.get('total_weight_lbs', 0) or 0)
            pad_shape        = payload.get('pad_shape', 'Rectangular')
            pad_length_in    = float(payload.get('pad_length_in', 0) or 0)
            pad_width_in     = float(payload.get('pad_width_in', 0) or 0)
            pad_diameter_in  = float(payload.get('pad_diameter_in', 0) or 0)
            cover_ft         = float(payload.get('cover_ft', 0) or 0)
            fill_pcf         = float(payload.get('fill_pcf', _LL_FILL_PCF_DEFAULT) or _LL_FILL_PCF_DEFAULT)
            load_factor_pct  = float(payload.get('load_factor_pct', 75.0) or 75.0)
            config           = payload.get('config', 'SC')
            result = calc_outrigger_load(total_weight_lbs, pad_shape, pad_length_in, pad_width_in,
                                          pad_diameter_in, cover_ft, fill_pcf, load_factor_pct, config)
        elif calc_type == 'excavation_slope':
            result = calc_excavation_slope(payload)
        elif calc_type == 'stepped_backfill':
            result = calc_stepped_backfill(payload)
        elif calc_type == 'min_cover_burial':
            result = calc_min_cover_burial(payload)
        elif calc_type == 'min_distance_structure':
            result = calc_min_distance_structure(payload)
        elif calc_type == 'complex_shape_builder':
            result = calc_complex_shape_builder(payload)
        elif calc_type == 'pt_row':
            result = calc_pt_row(payload)
        elif calc_type == 'site_concept':
            # Internal estimating tool only — never served on the
            # client-facing BETA build (PRICING_ENABLED=False).
            # (abort() would be swallowed by the except below → 500.)
            if not PRICING_ENABLED:
                return jsonify({'error': f'Unknown calc_type: {calc_type}'}), 404
            result = calc_site_concept(payload)
        else:
            return jsonify({'error': f'Unknown calc_type: {calc_type}'}), 400

        if 'error' in result:
            return jsonify(result), 400

        return jsonify(result)
    except Exception as exc:
        import traceback
        return jsonify({'error': str(exc), 'trace': traceback.format_exc()}), 500


# ══════════════════════════════════════════════════════════════════
#  ROUTE: /design-tools/download_pdf  —  single-page submittal PDF
# ══════════════════════════════════════════════════════════════════
@app.route('/design-tools/download_pdf', methods=['POST'])
def design_tools_download_pdf():
    try:
        data      = request.get_json(force=True)
        calc_type = data.get('calc_type', '')
        payload   = data.get('inputs', {})
        project_name = data.get('project_name') or None

        if calc_type == 'buoyancy':
            result = calc_buoyancy(payload)
            if 'error' in result:
                return jsonify(result), 400
            buffer = build_buoyancy_pdf(payload, result, project_name=project_name)
            download_name = 'AquaCell_Buoyancy_Check.pdf'
        elif calc_type == 'loading_truck':
            traffic_load = payload.get('traffic_load', 'HS20')
            cover_ft     = float(payload.get('cover_ft', 0) or 0)
            config       = payload.get('config', 'SC')
            fill_pcf     = float(payload.get('fill_pcf', _LL_FILL_PCF_DEFAULT) or _LL_FILL_PCF_DEFAULT)
            if cover_ft <= 0:
                return jsonify({'error': 'Enter a valid cover depth.'}), 400
            result = calc_astm_f2787_truck(traffic_load, cover_ft, config, fill_pcf)
            if result is None:
                return jsonify({'error': 'Enter a valid cover depth.'}), 400
            buffer = build_loading_truck_pdf(payload, result, project_name=project_name)
            download_name = f"AquaCell_Loading_Truck_{result['traffic_load']}.pdf"
        elif calc_type == 'loading_outrigger':
            total_weight_lbs = float(payload.get('total_weight_lbs', 0) or 0)
            pad_shape        = payload.get('pad_shape', 'Rectangular')
            pad_length_in    = float(payload.get('pad_length_in', 0) or 0)
            pad_width_in     = float(payload.get('pad_width_in', 0) or 0)
            pad_diameter_in  = float(payload.get('pad_diameter_in', 0) or 0)
            cover_ft         = float(payload.get('cover_ft', 0) or 0)
            fill_pcf         = float(payload.get('fill_pcf', _LL_FILL_PCF_DEFAULT) or _LL_FILL_PCF_DEFAULT)
            load_factor_pct  = float(payload.get('load_factor_pct', 75.0) or 75.0)
            config           = payload.get('config', 'SC')
            result = calc_outrigger_load(total_weight_lbs, pad_shape, pad_length_in, pad_width_in,
                                          pad_diameter_in, cover_ft, fill_pcf, load_factor_pct, config)
            if 'error' in result:
                return jsonify(result), 400
            buffer = build_loading_outrigger_pdf(payload, result, project_name=project_name)
            download_name = 'AquaCell_Loading_Outrigger.pdf'
        elif calc_type == 'excavation_slope':
            result = calc_excavation_slope(payload)
            if 'error' in result:
                return jsonify(result), 400
            buffer = build_excavation_slope_pdf(payload, result, project_name=project_name)
            download_name = 'AquaCell_Excavation_Slope.pdf'
        elif calc_type == 'stepped_backfill':
            result = calc_stepped_backfill(payload)
            if 'error' in result:
                return jsonify(result), 400
            buffer = build_stepped_backfill_pdf(payload, result, project_name=project_name)
            download_name = 'AquaCell_Stepped_Backfill.pdf'
        elif calc_type == 'min_cover_burial':
            result = calc_min_cover_burial(payload)
            if 'error' in result:
                return jsonify(result), 400
            buffer = build_min_cover_burial_pdf(payload, result, project_name=project_name)
            download_name = 'AquaCell_Min_Cover_Burial_Depth.pdf'
        elif calc_type == 'min_distance_structure':
            result = calc_min_distance_structure(payload)
            if 'error' in result:
                return jsonify(result), 400
            buffer = build_min_dist_struct_pdf(payload, result, project_name=project_name)
            download_name = 'AquaCell_Min_Distance_from_Structure.pdf'
        elif calc_type == 'complex_shape_builder':
            result = calc_complex_shape_builder(payload)
            if 'error' in result:
                return jsonify(result), 400
            buffer = build_complex_shape_pdf(payload, result, project_name=project_name)
            download_name = 'AquaCell_Complex_Shape_Schematic.pdf'
        elif calc_type == 'crate_comparison':
            result = calc_crate_comparison(payload)
            if 'error' in result:
                return jsonify(result), 400
            buffer = build_crate_comparison_pdf(payload, result, project_name=project_name)
            download_name = 'AquaCell_Crate_Comparison.pdf'
        elif calc_type == 'site_overlay':
            image_data_url = data.get('image', '')
            if not image_data_url:
                return jsonify({'error': 'No overlay image was received.'}), 400
            meta = data.get('meta', {}) or {}
            buffer = build_site_overlay_pdf(image_data_url, project_name=project_name, meta=meta)
            download_name = 'AquaCell_Site_Overlay.pdf'
        elif calc_type == 'site_concept':
            # Internal estimating tool only (see /design-tools/calculate).
            if not PRICING_ENABLED:
                return jsonify({'error': f'Unknown calc_type: {calc_type}'}), 404
            image_data_url = data.get('image', '')
            if not image_data_url:
                return jsonify({'error': 'No plan image was received.'}), 400
            # Numbers are always recomputed from the tank inputs — the
            # browser supplies only the composited plan image.
            result = calc_site_concept(payload)
            if 'error' in result:
                return jsonify(result), 400
            buffer = build_site_concept_pdf(image_data_url, payload, result, project_name=project_name)
            download_name = 'AquaCell_Site_Concept.pdf'
        elif calc_type == 'pt_row':
            result = calc_pt_row(payload)
            buffer = build_pt_row_pdf(payload, result, project_name=project_name)
            download_name = 'AquaCell_PT-ROW_Sizing.pdf'
        elif calc_type == 'stage_storage':
            # Stage-Storage runs client-side; the browser sends the rendered
            # summary rows, table rows and chart image — layout only here.
            try:
                summary = [(str(p[0]), str(p[1])) for p in (data.get('summary') or [])]
                rows = [tuple(float(v) for v in (r[0], r[1], r[2], r[3])) for r in (data.get('rows') or [])]
            except (TypeError, ValueError, IndexError):
                return jsonify({'error': 'Invalid stage-storage data.'}), 400
            if not rows:
                return jsonify({'error': 'No stage-storage table was received.'}), 400
            buffer = build_stage_storage_pdf(summary, rows, data.get('image', ''), project_name=project_name)
            download_name = 'AquaCell_Stage_Storage_Report.pdf'
        else:
            return jsonify({'error': f'Unknown calc_type: {calc_type}'}), 400

        # Append sanitized project name to the filename (kept in sync with the
        # client-side acPdfName() helper in design_tools.html). Blank names are
        # a no-op, preserving the original base filename.
        if project_name:
            import re as _re
            _clean = _re.sub(r'[^A-Za-z0-9\-_ ]', '_', str(project_name)).strip()
            _clean = _re.sub(r'\s+', '_', _clean)
            _clean = _re.sub(r'_+', '_', _clean).strip('_')
            if _clean:
                if download_name.lower().endswith('.pdf'):
                    download_name = download_name[:-4] + '_' + _clean + '.pdf'
                else:
                    download_name = download_name + '_' + _clean

        return send_file(
            buffer,
            mimetype='application/pdf',
            as_attachment=True,
            download_name=download_name
        )
    except Exception as exc:
        import traceback
        return jsonify({'error': str(exc), 'trace': traceback.format_exc()}), 500


# ══════════════════════════════════════════════════════════════════
#  ROUTE: /multi/download_quote  —  Multi-Tank Quote PDF
# ══════════════════════════════════════════════════════════════════
@app.route('/multi/download_quote', methods=['POST'])
def multi_download_quote():
    try:
        data = request.get_json(force=True)

        project_name    = data.get('project_name', 'Project')
        project_num     = data.get('project_num', '')
        location        = data.get('location', '')
        site_address    = data.get('site_address', '')
        client          = data.get('client', '')
        estimator       = data.get('estimator', '')
        estimator_email = data.get('estimator_email', '')
        project_notes   = data.get('project_notes', '')
        freight_pct     = float(data.get('freight_pct', 10) or 10)
        markup_pct      = float(data.get('markup_pct', 0) or 0)

        tanks_in     = data.get('tanks', [])
        tank_results = [calc_tank(t) for t in tanks_in]
        cum          = cumulative_bom(tank_results)

        # Pricing — component-based, computed client-side (mirrors single-tank).
        # JS is the source of truth for UNIT_PRICES; backend displays the sent values.
        tank_storage_total = cum['tank_storage']
        floor_cost     = float(data.get('floor_cost', 0) or 0)
        subtotal       = float(data.get('subtotal', 0) or 0)          # selling price (after markup)
        freight_cost   = float(data.get('freight_cost', 0) or 0)
        total_w_freight = float(data.get('total_with_freight', 0) or (subtotal + freight_cost))
        cost_per_ft3   = float(data.get('cost_per_ft3', 0) or 0)      # selling ÷ tank ft³ (display only)

        def money(v):
            return f'${v:,.2f}'

        contingency_override = data.get('contingency_override', None)
        if contingency_override is not None:
            contingency_all = max(0, int(contingency_override))
        else:
            contingency_all = max(0,
                math.ceil(cum['base_units'] / _MT_PALLETS['base']) * _MT_PALLETS['base'] - cum['base_units'])

        generated_str = datetime.datetime.now().strftime('%m/%d/%Y')
        logo_path = os.path.join(app.static_folder, 'aquacell-logo.png')

        # ── PDF Canvas ──────────────────────────────────────────────
        buffer = io.BytesIO()
        c = _FootnoteCanvas(buffer, pagesize=letter, footnote=_sc_extended_footnote(tanks_in))
        W, H = letter

        # ── Quote helpers ────────────────────────────────────────────
        QNY  = colors.HexColor('#003366')
        QLGY = colors.HexColor('#f2f2f2')
        QMGY = colors.HexColor('#d0d0d0')
        QTBL = colors.HexColor('#2980b9')
        QYLW = colors.HexColor('#f7dc6f')

        LQ = 28
        RQ = 28
        QW = W - LQ - RQ

        def q_rule(cy, thick=0.5, clr=QMGY):
            c.setStrokeColor(clr)
            c.setLineWidth(thick)
            c.line(LQ, cy, LQ + QW, cy)

        def q_rect(x, y, w, h, fill, stroke=None, stroke_clr=None):
            c.setFillColor(fill)
            if stroke and stroke_clr:
                c.setStrokeColor(stroke_clr)
                c.setLineWidth(stroke)
            c.rect(x, y, w, h, fill=1, stroke=1 if stroke else 0)

        def q_text(x, y, text, font=_F_REG, size=8, color=BLACK, align='left'):
            c.setFont(font, size)
            c.setFillColor(color)
            if align == 'right':
                c.drawRightString(x, y, str(text))
            elif align == 'center':
                c.drawCentredString(x, y, str(text))
            else:
                c.drawString(x, y, str(text))

        cur_y = [H - 28]  # mutable for nested helpers

        def new_page_header(title):
            c.showPage()
            cur_y[0] = H - 28
            q_rect(LQ, cur_y[0] - 30, QW, 30, QNY)
            q_text(W / 2, cur_y[0] - 20, title, _F_HEAD, 10, WHITE, 'center')
            q_text(LQ + 4, cur_y[0] - 20, project_name or '—', _F_REG, 8, colors.HexColor('#93c5fd'))
            q_text(LQ + QW - 4, cur_y[0] - 20, generated_str, _F_REG, 8, colors.HexColor('#94a3b8'), 'right')
            cur_y[0] -= 38

        # ── PAGE 1: HEADER ───────────────────────────────────────────
        y = H - 28

        if logo_path and os.path.exists(logo_path):
            try:
                img = ImageReader(logo_path)
                c.drawImage(img, LQ, y - 44, width=130, height=44,
                            preserveAspectRatio=True, mask='auto')
            except Exception:
                pass
        # Title font shrinks if needed so it stays clear of the logo and the project-number box.
        _mq_title = 'MULTI-TANK MATERIALS QUOTE'
        _mq_tsz = 18
        _mq_max_w = 2 * min(W / 2 - (LQ + 134), (W - RQ - 134) - W / 2)
        while _mq_tsz > 10 and c.stringWidth(_mq_title, _F_HEAD, _mq_tsz) > _mq_max_w:
            _mq_tsz -= 0.5
        q_text(W / 2, y - 14, _mq_title, _F_HEAD, _mq_tsz, QNY, 'center')
        q_text(W / 2, y - 28, f'{len(tank_results)} Tank(s)  |  Combined AquaCell System',
               _F_REG, 9, GRAY, 'center')
        # Project number box — border only, no fill, so it does not mask the title
        c.setStrokeColor(QMGY)
        c.setLineWidth(0.8)
        c.rect(W - RQ - 130, y - 52, 130, 38, fill=0, stroke=1)
        q_text(W - RQ - 65, y - 28, project_num if project_num else '—', _F_BOLD, 16, QNY, 'center')
        q_text(W - RQ - 65, y - 44, 'PROJECT #', _F_REG, 7, GRAY, 'center')
        y -= 62
        q_rule(y)
        y -= 4

        # Project info grid
        q_text(LQ,        y - 8,  'CLIENT:',       _F_BOLD, 8, QNY)
        q_text(LQ + 50,   y - 8,  client or '—',   _F_REG, 8, BLACK)
        q_text(W / 2,     y - 8,  'DATE',           _F_BOLD, 8, QNY)
        q_text(W/2 + 36,  y - 8,  generated_str,    _F_REG, 8, BLACK)
        q_text(LQ,        y - 20, 'PROJECT NAME:',  _F_BOLD, 8, QNY)
        q_text(LQ + 80,   y - 20, project_name or '—', _F_REG, 8, BLACK)
        q_text(W / 2,     y - 20, 'PREPARED BY:',   _F_BOLD, 8, QNY)
        q_text(W/2 + 92,  y - 20, estimator or '—', _F_REG, 8, BLACK)
        q_text(LQ,        y - 32, 'LOCATION:',      _F_BOLD, 8, QNY)
        q_text(LQ + 60,   y - 32, location or '—',  _F_REG, 8, BLACK)
        q_text(W / 2,     y - 32, 'EMAIL:',         _F_BOLD, 8, QNY)
        q_text(W/2 + 52,  y - 32, estimator_email or '—', _F_REG, 8, BLACK)
        q_text(LQ,        y - 44, 'SITE ADDRESS:',  _F_BOLD, 8, QNY)
        q_text(LQ + 78,   y - 44, site_address or '—', _F_REG, 8, BLACK)
        y -= 56
        q_rule(y)
        y -= 8

        if project_notes.strip():
            q_rect(LQ, y - 14, QW, 14, QNY)
            q_text(W / 2, y - 10, project_notes[:120], _F_BOLD, 7, WHITE, 'center')
            y -= 18

        # Storage banner
        q_rect(LQ,        y - 28, QW / 2, 28, QNY)
        q_text(LQ + 6,    y - 10, 'TOTAL AQUACELL TANK STORAGE (ALL TANKS)', _F_BOLD, 7, WHITE)
        q_text(LQ + 6,    y - 22, f'{cum["tank_storage"]:,.0f} FT\u00b3', _F_BOLD, 12, QYLW)
        q_rect(LQ + QW/2, y - 28, QW / 2, 28, QTBL)
        q_text(LQ + QW/2 + 6, y - 10, 'COMBINED SYSTEM TOTAL STORAGE (TANK + STONE)', _F_BOLD, 7, WHITE)
        q_text(LQ + QW/2 + 6, y - 22, f'{cum["total_storage"]:,.0f} FT\u00b3', _F_BOLD, 12, WHITE)
        y -= 34

        # Per-tank summary table
        q_rect(LQ, y - 14, QW, 14, QNY)
        q_text(W / 2, y - 10, 'PER-TANK SUMMARY', _F_BOLD, 8.5, WHITE, 'center')
        y -= 14

        # Per-tank summary columns — W×L and cover depth removed (cover/FoS
        # verification lives on the Tank Summary PDF, not the customer quote).
        col_lbl = LQ + 4    # TANK label
        col_cfg = LQ + 100  # CONFIG
        col_ht  = LQ + 190  # HT(ft)
        col_sto = LQ + 260  # TANK FT³
        col_bu  = LQ + 350  # BASE
        col_sp  = LQ + 420  # SIDE
        col_bp  = LQ + 490  # BOT

        hdr_cols = [
            ('TANK',          col_lbl),
            ('CONFIG',        col_cfg),
            ('HT (ft)',       col_ht),
            ('TANK FT\u00b3', col_sto),
            ('BASE',          col_bu),
            ('SIDE',          col_sp),
            ('BOT',           col_bp),
        ]
        q_rect(LQ, y - 13, QW, 13, colors.HexColor('#1a5276'))
        for lbl, x in hdr_cols:
            q_text(x, y - 9, lbl, _F_BOLD, 6.5, WHITE)
        y -= 13

        for i, r in enumerate(tank_results):
            shade = QLGY if i % 2 == 0 else WHITE
            q_rect(LQ, y - 13, QW, 13, shade)
            q_text(col_lbl, y - 9, r['tank_label'][:16],            _F_BOLD, 7, QNY)
            q_text(col_cfg, y - 9, f"{r['config']}-{r['layers']}", _F_REG, 7, BLACK)
            q_text(col_ht,  y - 9, f"{r['tank_height']}",          _F_REG, 7, BLACK)
            q_text(col_sto, y - 9, f"{r['tank_storage']:,.0f}",     _F_BOLD, 7, QNY)
            q_text(col_bu,  y - 9, str(r['base_units']),            _F_REG, 7, BLACK)
            q_text(col_sp,  y - 9, str(r['side_plates']),           _F_REG, 7, BLACK)
            q_text(col_bp,  y - 9, str(r['bottom_plates']),         _F_REG, 7, BLACK)
            y -= 13

        # Totals row
        q_rect(LQ, y - 14, QW, 14, colors.HexColor('#1e3a8a'))
        q_text(col_lbl, y - 10, f"TOTAL ({len(tank_results)} TANKS)", _F_BOLD, 7, WHITE)
        q_text(col_sto, y - 10, f"{cum['tank_storage']:,.0f}", _F_BOLD, 8, QYLW)
        q_text(col_bu,  y - 10, str(cum['base_units']),    _F_BOLD, 7, WHITE)
        q_text(col_sp,  y - 10, str(cum['side_plates']),   _F_BOLD, 7, WHITE)
        q_text(col_bp,  y - 10, str(cum['bottom_plates']), _F_BOLD, 7, WHITE)
        y -= 20

        # Cumulative BOM section
        q_rect(LQ, y - 14, QW, 14, QNY)
        q_text(W / 2, y - 10,
               'CUMULATIVE BILL OF MATERIALS \u2014 AQUACELL COMPONENTS',
               _F_BOLD, 8.5, WHITE, 'center')
        y -= 14

        bom_col_ln  = LQ + 4;   bom_col_pc = LQ + 32
        bom_col_ds  = LQ + 110; bom_col_qt = LQ + QW - 140
        bom_col_un  = LQ + QW - 80; bom_col_wt = LQ + QW - 4

        q_rect(LQ, y - 13, QW, 13, colors.HexColor('#1a5276'))
        for lbl, x in [('LINE', bom_col_ln), ('PART CODE', bom_col_pc),
                        ('DESCRIPTION', bom_col_ds), ('QTY', bom_col_qt),
                        ('UNITS', bom_col_un), ('WEIGHT (lbs)', bom_col_wt)]:
            if lbl == 'WEIGHT (lbs)':
                q_text(x, y - 9, lbl, _F_BOLD, 6.5, WHITE, 'right')
            else:
                q_text(x, y - 9, lbl, _F_BOLD, 6.5, WHITE)
        y -= 13

        wt_map = {
            'base_units':('base',25.18), 'side_plates':('side',4.91),
            'bottom_plates':('bottom',7.86), 'pipe_connectors':('pipe',2.70),
            'top_adapters_12':('adapter12',11.02), 'top_adapters_16':('adapter16',22.00),
            'contingency':('base',25.18),
        }
        bom_rows_q = [
            ('1', '3091506',    'AQUACELL BASE UNIT',                              cum['base_units'],      'EACH', 'base_units'),
            ('2', '2476600003', 'AQUACELL SIDE PLATE',                             cum['side_plates'],     'EACH', 'side_plates'),
            ('3', '2476600001', 'AQUACELL BOTTOM PLATE',                           cum['bottom_plates'],   'EACH', 'bottom_plates'),
            ('4', '2476631200', 'AQUACELL 8\u201312\u2033 PIPE CONNECTOR',         cum['pipe_connectors'], 'EACH', 'pipe_connectors'),
            ('5', '3085857',    'AQUACELL TOP CONNECTOR (12\u2033)',               cum['top_adapters_12'], 'EACH', 'top_adapters_12'),
            ('5', '2476842000', 'AQUACELL TOP CONNECTOR (16\u2033)',               cum['top_adapters_16'], 'EACH', 'top_adapters_16'),
            ('6', '3091506',    '**CONTINGENCY BASE UNITS (FULL PALLET ROUNDING)', contingency_all,        'EACH', 'contingency'),
        ]
        total_weight_all = 0
        for i, (ln, pc, ds, qt, un, wkey) in enumerate(bom_rows_q):
            shade = QLGY if i % 2 == 0 else WHITE
            q_rect(LQ, y - 13, QW, 13, shade)
            _, wt_each = wt_map.get(wkey, ('', 0))
            row_wt = round(qt * wt_each, 1) if qt else 0
            total_weight_all += row_wt
            q_text(bom_col_ln, y - 9, ln,  _F_REG, 7, BLACK)
            q_text(bom_col_pc, y - 9, pc,  _F_REG, 7, BLACK)
            q_text(bom_col_ds, y - 9, ds,  _F_REG, 7, BLACK)
            q_text(bom_col_qt + 30, y - 9, str(qt) if qt else '0', _F_BOLD, 7.5, QNY, 'right')
            q_text(bom_col_un, y - 9, un,  _F_REG, 7, BLACK)
            q_text(bom_col_wt, y - 9, f'{row_wt:,.1f}', _F_REG, 7, GRAY, 'right')
            y -= 13

        q_rect(LQ, y - 13, QW, 13, colors.HexColor('#1e3a8a'))
        q_text(bom_col_ds, y - 9, 'COMBINED SYSTEM WEIGHT', _F_BOLD, 7.5, WHITE)
        q_text(bom_col_wt, y - 9, f'{total_weight_all:,.1f} lbs', _F_BOLD, 8, QYLW, 'right')
        y -= 18

        # ════════════════════════════════════════
        #  PROVIDED BY OTHERS SECTION
        # ════════════════════════════════════════
        QRED_MT2 = colors.HexColor('#c0392b')
        q_rect(LQ, y - 13, QW, 13, QRED_MT2)
        q_text(W / 2, y - 9,
               'RECOMMENDED BY WAVIN — PROVIDED BY OTHERS  (ESTIMATES FOR REFERENCE ONLY — SUBJECT TO VERIFICATION)',
               _F_BOLD, 7, WHITE, 'center')
        y -= 13

        # Others table header — LINE, DESCRIPTION, QUANTITY, UNITS
        oth_col_ln  = LQ + 4
        oth_col_ds  = LQ + 28
        oth_col_qt  = LQ + QW - 80
        oth_col_un  = LQ + QW - 4

        q_rect(LQ, y - 13, QW, 13, colors.HexColor('#922b21'))
        q_text(oth_col_ln, y - 9, 'LINE',        _F_BOLD, 6.5, WHITE)
        q_text(oth_col_ds, y - 9, 'DESCRIPTION', _F_BOLD, 6.5, WHITE)
        q_text(oth_col_qt, y - 9, 'QUANTITY',    _F_BOLD, 6.5, WHITE, 'right')
        q_text(oth_col_un, y - 9, 'UNITS',       _F_BOLD, 6.5, WHITE, 'right')
        y -= 13

        # Cumulative geo conversion ft² → yd²
        cum_geoTank_yd2_adj = int(cum.get('geoTank_yd2_adj', round(cum['geoTank'] / 9, 0)))
        cum_geoStone_yd2 = int(round(cum['geoStone'] / 9, 0))
        cum_stone_yd3    = int(cum['stone_yd3'])
        cum_adapters     = cum['top_adapters_12'] + cum['top_adapters_16']
        geoWaste_pct     = tank_results[0]['geoWaste'] if tank_results else 20

        # Geogrid combined
        cum_geogrid_top  = int(cum.get('geogrid_top_yd2', 0))
        cum_geogrid_bot  = int(cum.get('geogrid_bottom_yd2', 0))
        cum_geogrid_total = cum_geogrid_top + cum_geogrid_bot
        geogrid_desc = (
            f'BIAXIAL GEOGRID (INTEGRALLY FORMED POLYPROPYLENE) + {geoWaste_pct}% WASTE'
            + (f'  [TOP: {cum_geogrid_top} SY + BOTTOM: {cum_geogrid_bot} SY]'
               if cum_geogrid_top > 0 and cum_geogrid_bot > 0 else '')
        )

        # Liner label
        cum_liner_tank  = int(cum.get('liner_tank_yd2', 0))
        cum_liner_stone = int(cum.get('liner_stone_yd2', 0))
        cum_liner_total = int(cum.get('liner_total_yd2', 0))
        any_liner_tank  = any(r.get('liner_on_tank',  False) for r in tank_results)
        any_liner_stone = any(r.get('liner_on_stone', False) for r in tank_results)
        if any_liner_tank and any_liner_stone:
            liner_desc = (f'WATERTIGHT GEOMEMBRANE LINER (MIN. 30 MIL) \u2014 TANK + STONE ENVELOPE'
                          f'  [{cum_liner_tank} SY TANK + {cum_liner_stone} SY STONE]')
        elif any_liner_tank:
            liner_desc = 'WATERTIGHT GEOMEMBRANE LINER (MIN. 30 MIL) \u2014 TANK ENVELOPE  (AQ-100-03.2)'
        elif any_liner_stone:
            liner_desc = 'WATERTIGHT GEOMEMBRANE LINER (MIN. 30 MIL) \u2014 STONE BACKFILL ENVELOPE  (AQ-100-03.4)'
        else:
            liner_desc = 'WATERTIGHT GEOMEMBRANE LINER (MIN. 30 MIL) \u2014 NOT SPECIFIED'

        # Liner protection non-woven (AQ-100-03.4 Note C) — one matching
        # non-woven layer per selected liner envelope. cum_liner_total already
        # equals cum_liner_tank + cum_liner_stone (waste baked in), so it is the
        # protection quantity. Mirrors the single-tank quote and the dashboard JS.
        if any_liner_tank and any_liner_stone:
            liner_prot_desc = (f'NON-WOVEN GEOTEXTILE (MIN. 6 OZ./YD\u00b2) + {geoWaste_pct}% WASTE '
                               f'(LINER PROTECTION \u2014 TANK + STONE FACES, AQ-100-03.4)')
        elif any_liner_tank:
            liner_prot_desc = (f'NON-WOVEN GEOTEXTILE (MIN. 6 OZ./YD\u00b2) + {geoWaste_pct}% WASTE '
                               f'(LINER PROTECTION \u2014 TANK ENVELOPE FACE, AQ-100-03.4)')
        elif any_liner_stone:
            liner_prot_desc = (f'NON-WOVEN GEOTEXTILE (MIN. 6 OZ./YD\u00b2) + {geoWaste_pct}% WASTE '
                               f'(LINER PROTECTION \u2014 STONE ENVELOPE FACE, AQ-100-03.4)')
        else:
            liner_prot_desc = ''

        others_rows_mt = [
            ('A', f'NON-WOVEN GEOTEXTILE (MIN. 6 OZ./YD\u00b2) + {geoWaste_pct}% WASTE (TANK ONLY)',
             cum_geoTank_yd2_adj, 'SQ YD'),
            ('B', f'NON-WOVEN GEOTEXTILE (MIN. 6 OZ./YD\u00b2) + {geoWaste_pct}% WASTE (BACKFILL ONLY)',
             cum_geoStone_yd2, 'SQ YD'),
            ('C', f'WOVEN MONOFILAMENT GEOTEXTILE \u2014 PT-ROW\u2122 PRE-TREATMENT + {geoWaste_pct}% WASTE',
             int(cum.get('ptrow_woven_yd2', 0)), 'SQ YD'),
            ('D', geogrid_desc, cum_geogrid_total, 'SQ YD'),
            ('E', 'CASTINGS FOR VENTING / INSPECTION PORTS / INLETS', int(cum_adapters), 'EACH'),
            ('F', 'LARGE DIAMETER PIPE CONNECTION (18\u201336\u2033) \u2014 GEOTEXTILE BOOT / ABUTMENT',
             int(cum.get('large_pipe_qty', 0)), 'EACH'),
            ('G', 'STONE BACKFILL OR SELECT BACKFILL ESTIMATED FOR UG SYSTEM + 10%', cum_stone_yd3, 'CU YD'),
            ('H', liner_desc, cum_liner_total, 'SQ YD'),
        ]
        # Line I — liner protection non-woven, only when a liner is specified.
        if cum_liner_total > 0 and liner_prot_desc:
            others_rows_mt.append(('I', liner_prot_desc, cum_liner_total, 'SQ YD'))

        max_ds_chars = 90
        for i, (ln, ds, qt, un) in enumerate(others_rows_mt):
            shade = QLGY if i % 2 == 0 else WHITE
            rh = 20 if len(ds) > max_ds_chars else 13
            q_rect(LQ, y - rh, QW, rh, shade)
            q_text(oth_col_ln, y - (rh // 2) - 2, ln, _F_BOLD, 7, colors.HexColor('#922b21'))
            if len(ds) <= max_ds_chars:
                q_text(oth_col_ds, y - (rh // 2) - 2, ds, _F_REG, 7, BLACK)
            else:
                split = ds.rfind(' ', 0, max_ds_chars)
                if split == -1:
                    split = max_ds_chars
                q_text(oth_col_ds, y - 5,  ds[:split],      _F_REG, 6.5, BLACK)
                q_text(oth_col_ds, y - 13, ds[split+1:],    _F_REG, 6.5, BLACK)
            q_text(oth_col_qt, y - (rh // 2) - 2, str(qt) if qt else '0',
                   _F_BOLD, 7.5, colors.HexColor('#922b21'), 'right')
            q_text(oth_col_un, y - (rh // 2) - 2, un, _F_REG, 7, BLACK, 'right')
            y -= rh

        y -= 8

        # Pricing block
        if subtotal > 0:
            _basis = ''
            if cost_per_ft3 > 0:
                _basis = f'${cost_per_ft3:.4f}/ft\u00b3 \u00d7 {tank_storage_total:,.1f} ft\u00b3 tank storage'
            q_rect(LQ, y - 13, QW - 120, 13, QLGY)
            q_text(LQ + 4, y - 9, _basis, _F_OBL, 7, GRAY)
            q_rect(LQ + QW - 120, y - 13, 120, 13, QNY)
            q_text(LQ + QW - 4, y - 9, 'AQUACELL SUB-TOTAL', _F_BOLD, 7, WHITE, 'right')
            y -= 13
            q_rect(LQ + QW - 120, y - 13, 120, 13, QLGY)
            q_text(LQ + QW - 4, y - 9, money(subtotal), _F_BOLD, 8.5, QNY, 'right')
            y -= 18

        QGRN_MT = colors.HexColor('#1a7a3a')
        QRED_MT = colors.HexColor('#c0392b')
        y -= 6
        totals_rows = [
            ('AQUACELL SUB-TOTAL',                    money(subtotal),            QNY,  QLGY),
            ('ESTIMATED TAXES*',                      '$0.00  (TBD at purchase)', GRAY, WHITE),
            (f'ESTIMATED FREIGHT* ({freight_pct:.1f}%)', money(freight_cost),
             colors.HexColor('#784212'), colors.HexColor('#fef9e7')),
            ('ESTIMATED TOTAL',                       money(total_w_freight),     QGRN_MT, colors.HexColor('#eafaf1')),
        ]
        tot_lbl_w = 160; tot_val_w = 110
        tx_lbl = LQ + QW - tot_lbl_w - tot_val_w - 4
        tx_val = LQ + QW - tot_val_w
        for lbl, val, fg, bg in totals_rows:
            q_rect(tx_lbl - 4, y - 15, tot_lbl_w + tot_val_w + 8, 15, bg)
            q_text(tx_lbl + tot_lbl_w - 4, y - 5, lbl, _F_BOLD, 8, fg, 'right')
            q_text(tx_val + tot_val_w - 4,  y - 5, val, _F_BOLD, 9, fg, 'right')
            q_rule(y - 15, thick=0.3, clr=QMGY)
            y -= 15

        y -= 8
        for note in [
            '*ESTIMATED TAXES & FREIGHT TO BE DETERMINED AT TIME OF PURCHASE',
            '*THIS QUOTE IS VALID FOR 30 DAYS FROM THE DATE OF ISSUANCE. SUBJECT TO CHANGE AFTER THIS DATE',
        ]:
            q_text(W / 2, y, note, _F_BOLD, 7, QRED_MT, 'center')
            y -= 11

        y -= 6
        disc = (
            "Disclaimer: This calculator provides preliminary, conceptual estimates only. "
            "Wavin's assistance in sizing or product selection is advisory and does not constitute "
            "design responsibility or guarantee system performance. The Engineer of Record (EoR) is "
            "solely responsible for verifying all design parameters. AquaCell dimensions and "
            "assumptions follow published product data. FINAL LAYOUTS, CAPACITIES, AND INSTALLATION "
            "DEPTHS MUST BE CONFIRMED BY A LICENSED PROFESSIONAL ENGINEER."
        )
        c.setFillColor(GRAY)
        c.setFont(_F_REG, 6.5)
        disc_words = disc.split()
        dlines, dline = [], ''
        for w in disc_words:
            test = (dline + ' ' + w).strip()
            if len(test) <= 118:
                dline = test
            else:
                if dline:
                    dlines.append(dline)
                dline = w
        if dline:
            dlines.append(dline)
        for dl in dlines:
            c.drawString(LQ, y, dl)
            y -= 9

        # ── Quote page only — save and return ───────────────────────
        c.save()
        buffer.seek(0)

        safe_name = (project_name or 'Project').strip().replace(' ', '_')
        safe_num  = (project_num or '').strip().replace(' ', '_')
        name_part = '_'.join(filter(None, [safe_num, safe_name]))
        return send_file(
            buffer, as_attachment=True,
            download_name=f'AquaCell_MultiTank_Quote_{name_part}_{datetime.datetime.now().strftime("%m%d%Y")}.pdf',
            mimetype='application/pdf'
        )

    except Exception as exc:
        import traceback
        return jsonify({'error': str(exc), 'trace': traceback.format_exc()}), 500


# ══════════════════════════════════════════════════════════════════
#  ROUTE: /multi/download_price_csv  —  line-item pricing CSV for CS
# ══════════════════════════════════════════════════════════════════
@app.route('/multi/download_price_csv', methods=['POST'])
def multi_download_price_csv():
    try:
        import csv, io as _io
        data = request.get_json(force=True)

        project_name    = data.get('project_name', '')
        project_num     = data.get('project_num', '')
        client          = data.get('client', '')
        location        = data.get('location', '')
        site_address    = data.get('site_address', '')
        estimator       = data.get('estimator', '')
        estimator_email = data.get('estimator_email', '')
        generated_str   = datetime.datetime.now().strftime('%m/%d/%Y')

        tanks_in     = data.get('tanks', [])
        tank_results = [calc_tank(t) for t in tanks_in]
        cum          = cumulative_bom(tank_results)

        unit_prices  = data.get('unit_prices', {})
        p_base       = float(unit_prices.get('base',      42.47))
        p_side       = float(unit_prices.get('side',      21.31))
        p_bottom     = float(unit_prices.get('bottom',    18.71))
        p_pipe       = float(unit_prices.get('pipe',      28.53))
        p_adapter12  = float(unit_prices.get('adapter12', 96.54))
        p_adapter16  = float(unit_prices.get('adapter16', 170.60))

        markup_pct   = float(data.get('markup_pct', 0) or 0)
        markup_mult  = 1 / (1 - markup_pct / 100) if markup_pct < 100 else 1

        freight_pct  = float(data.get('freight_pct', 0) or 0)

        contingency_override = data.get('contingency_override', None)
        if contingency_override is not None:
            contingency_all = max(0, int(contingency_override))
        else:
            contingency_all = max(0,
                math.ceil(cum['base_units'] / _MT_PALLETS['base']) * _MT_PALLETS['base'] - cum['base_units'])

        def sell_price(floor_unit):
            return floor_unit * markup_mult

        rows = [
            ('1', '3091506',    'AquaCell Base Unit',                   cum['base_units'],      'EACH', p_base),
            ('2', '2476600003', 'AquaCell Side Plate',                  cum['side_plates'],     'EACH', p_side),
            ('3', '2476600001', 'AquaCell Bottom Plate',                cum['bottom_plates'],   'EACH', p_bottom),
            ('4', '2476631200', 'AquaCell 8-12" Pipe Connector',        cum['pipe_connectors'], 'EACH', p_pipe),
            ('5', '3085857',    'AquaCell Top Connector (12")',         cum['top_adapters_12'], 'EACH', p_adapter12),
            ('5', '2476842000', 'AquaCell Top Connector (16")',         cum['top_adapters_16'], 'EACH', p_adapter16),
            ('6', '3091506',    'AquaCell Base Unit - Contingency',     contingency_all,        'EACH', p_base),
        ]

        out = _io.StringIO()
        w   = csv.writer(out)

        # Project header block
        w.writerow(['AquaCell Order Pricing Export'])
        w.writerow(['Generated', generated_str])
        w.writerow(['Project Name', project_name])
        w.writerow(['Project #',    project_num])
        w.writerow(['Client',       client])
        w.writerow(['Location',     location])
        w.writerow(['Site Address', site_address])
        w.writerow(['Estimator',    estimator])
        w.writerow(['Email',        estimator_email])
        w.writerow([])

        # Column headers
        w.writerow(['Line', 'Part #', 'Description', 'Qty', 'Unit',
                    'Floor Unit Price', 'Sell Unit Price', 'Extended Floor', 'Extended Sell'])

        for ln, part, desc, qty, unit, unit_floor in rows:
            if qty == 0:
                continue
            unit_sell    = sell_price(unit_floor)
            ext_floor    = qty * unit_floor
            ext_sell     = qty * unit_sell
            w.writerow([ln, part, desc, qty, unit,
                        f'${unit_floor:,.2f}', f'${unit_sell:,.2f}',
                        f'${ext_floor:,.2f}',  f'${ext_sell:,.2f}'])

        # Totals
        total_floor = sum(r[5] * r[3] for r in rows if r[3] > 0)
        total_sell  = sum(sell_price(r[5]) * r[3] for r in rows if r[3] > 0)
        freight_est = total_sell * freight_pct / 100
        w.writerow([])
        w.writerow(['', '', '', '', 'TOTAL FLOOR COST', '', '', f'${total_floor:,.2f}', ''])
        w.writerow(['', '', '', '', 'TOTAL SELL PRICE', '', '', '', f'${total_sell:,.2f}'])
        w.writerow(['', '', '', '', f'ESTIMATED FREIGHT ({freight_pct:.1f}%)', '', '', '', f'${freight_est:,.2f}'])

        out.seek(0)
        buf = io.BytesIO(out.getvalue().encode('utf-8'))
        safe_name = (project_name or 'Project').strip().replace(' ', '_')
        safe_num  = (project_num or '').strip().replace(' ', '_')
        name_part = '_'.join(filter(None, [safe_num, safe_name]))
        return send_file(buf, as_attachment=True,
                         download_name=f'AquaCell_PriceExport_{name_part}_{datetime.datetime.now().strftime("%m%d%Y")}.csv',
                         mimetype='text/csv')

    except Exception as exc:
        import traceback
        return jsonify({'error': str(exc), 'trace': traceback.format_exc()}), 500


# ══════════════════════════════════════════════════════════════════
#  ROUTE: /multi/download_tank_summary  —  per-tank detail pages only
#  Separated from the quote so pricing is never accidentally shared.
# ══════════════════════════════════════════════════════════════════
@app.route('/multi/download_tank_summary', methods=['POST'])
def multi_download_tank_summary():
    try:
        data = request.get_json(force=True)

        project_name    = data.get('project_name', 'Project')
        project_num     = data.get('project_num', '')
        generated_str   = datetime.datetime.now().strftime('%m/%d/%Y')

        tanks_in     = data.get('tanks', [])
        tank_results = [calc_tank(t) for t in tanks_in]

        buffer = io.BytesIO()
        c = _FootnoteCanvas(buffer, pagesize=letter, footnote=_sc_extended_footnote(tanks_in))
        W, H = letter

        QNY  = colors.HexColor('#003366')
        QLGY = colors.HexColor('#f2f2f2')
        QMGY = colors.HexColor('#d0d0d0')

        LQ = 28
        RQ = 28
        QW = W - LQ - RQ

        def q_rect(x, y, w, h, fill, stroke=None, stroke_clr=None):
            c.setFillColor(fill)
            if stroke and stroke_clr:
                c.setStrokeColor(stroke_clr)
                c.setLineWidth(stroke)
            c.rect(x, y, w, h, fill=1, stroke=1 if stroke else 0)

        def q_text(x, y, text, font=_F_REG, size=8, color=BLACK, align='left'):
            c.setFont(font, size)
            c.setFillColor(color)
            if align == 'right':
                c.drawRightString(x, y, str(text))
            elif align == 'center':
                c.drawCentredString(x, y, str(text))
            else:
                c.drawString(x, y, str(text))

        cur_y = [H - 28]
        first_page = [True]

        def new_page_header(title):
            if first_page[0]:
                first_page[0] = False
            else:
                c.showPage()
            cur_y[0] = H - 28
            q_rect(LQ, cur_y[0] - 30, QW, 30, QNY)
            q_text(W / 2, cur_y[0] - 20, title, _F_HEAD, 10, WHITE, 'center')
            q_text(LQ + 4, cur_y[0] - 20, project_name or '—', _F_REG, 8, colors.HexColor('#93c5fd'))
            q_text(LQ + QW - 4, cur_y[0] - 20, generated_str, _F_REG, 8, colors.HexColor('#94a3b8'), 'right')
            cur_y[0] -= 38

        # Per-tank detail pages
        for ti, r in enumerate(tank_results):
            _pg_title = f"Tank Detail: {r['tank_label']}  ({r['config']}-{r['layers']})"
            new_page_header(_pg_title)
            y = cur_y[0]

            def _ensure_space(px):
                # Start a continuation page if the next block would run off the sheet.
                nonlocal y
                if y - px < 56:
                    new_page_header(_pg_title + '  (cont.)')
                    y = cur_y[0]

            def detail_row_mt(label, value, shade=False, status=None):
                # status: None | 'PASS' | 'FAIL' -> colors the status word green/red.
                nonlocal y
                _ensure_space(13)
                rh = 13
                if shade:
                    c.setFillColor(LGRAY)
                    c.rect(LQ, y - rh + 3, QW, rh, fill=1, stroke=0)
                c.setFillColor(GRAY)
                c.setFont(_F_REG, 7.5)
                c.drawString(LQ + 5, y - 3, label)
                if status in ('PASS', 'FAIL'):
                    scol = GREEN if status == 'PASS' else RED
                    c.setFont(_F_BOLD, 7.5)
                    sw = c.stringWidth(status, _F_BOLD, 7.5)
                    c.setFillColor(scol)
                    c.drawRightString(LQ + QW - 5, y - 3, status)
                    if value:
                        c.setFillColor(BLACK)
                        c.drawRightString(LQ + QW - 5 - sw - 4, y - 3, str(value))
                else:
                    c.setFillColor(BLACK)
                    c.setFont(_F_BOLD, 7.5)
                    c.drawRightString(LQ + QW - 5, y - 3, str(value))
                c.setStrokeColor(MGRAY)
                c.setLineWidth(0.25)
                c.line(LQ, y - rh + 3, LQ + QW, y - rh + 3)
                y -= rh

            def section_hdr_mt(title):
                nonlocal y
                _ensure_space(15 + 13)   # header + at least one row
                bh = 15
                c.setFillColor(NAVY)
                c.rect(LQ, y - bh + 4, QW, bh, fill=1, stroke=0)
                c.setFillColor(WHITE)
                c.setFont(_F_HEAD, 8)
                _x = LQ + 6
                if title.startswith('\u25a0'):      # ■ marker — drawn as a square, not a glyph
                    c.rect(_x, y - bh + 8, 5, 5, fill=1, stroke=0)
                    _x += 11
                    title = title.lstrip('\u25a0 ')
                c.drawString(_x, y - bh + 8, title)
                y -= bh + 2

            section_hdr_mt('\u25a0  STORAGE')
            detail_row_mt('AquaCell Tank Storage', f"{r['tank_storage']:,.1f} ft\u00b3", shade=False)
            detail_row_mt('Stone Backfill Storage', f"{r['stone_storage']:,.1f} ft\u00b3", shade=True)
            detail_row_mt('Total System Storage', f"{r['total_storage']:,.1f} ft\u00b3", shade=False)
            if r['min_storage'] > 0:
                detail_row_mt(f"Min Required Storage ({r['min_storage']:,.0f} ft\u00b3)", '',
                              shade=True, status=('PASS' if r['storage_ok'] else 'FAIL'))
            y -= 5

            section_hdr_mt('\u25a0  GEOMETRY')
            detail_row_mt('Snapped Tank (W \u00d7 L)', f"{r['tank_width']} ft \u00d7 {r['tank_length']} ft", shade=False)
            detail_row_mt('Crates per Layer', f"{r['crates_wide']} \u00d7 {r['crates_long']} = {r['crates_layer']}", shade=True)
            detail_row_mt('Number of Layers', str(r['layers']), shade=False)
            detail_row_mt('Tank Height', f"{r['tank_height']} ft", shade=True)
            detail_row_mt('Total System Depth', f"{r['total_system_depth']} ft", shade=False)
            detail_row_mt('Tank Perimeter', f"{r['used_perimeter']} ft", shade=True)
            y -= 5

            section_hdr_mt('\u25a0  COVER & LOAD')
            detail_row_mt('Surface Elevation', f"{r['surface_elev']} ft", shade=False)
            detail_row_mt('Tank Bottom Elevation', f"{r['tank_bottom_elev']} ft", shade=True)
            detail_row_mt('Tank Top Elevation', f"{r['tank_top_elev']} ft", shade=False)
            detail_row_mt(f"Cover Depth (min {r['min_cover']} ft)", f"{r['cover_depth']} ft \u2014",
                          shade=True, status=('PASS' if r['cover_ok'] else 'FAIL'))
            detail_row_mt('FoS \u2014 Dead Load', str(r['fos_dead'] or '\u2014'), shade=False)
            detail_row_mt('FoS \u2014 Live Load', str(r['fos_ll'] or '\u2014'), shade=True)
            y -= 5

            # ── Stone backfill (this tank) — per-layer net w/ inclusion ──
            section_hdr_mt('\u25a0  STONE BACKFILL  (provided by others \u2014 coordination estimates only)')
            _ensure_space(11)
            _sv_pct = int(round(r['stone_void'] * 100))
            c.setFillColor(GRAY)
            c.setFont(_F_OBL, 6.5)
            c.drawString(LQ + 5, y - 3,
                f"Storage by layer  (stone void ratio = {_sv_pct}%  |  net = gross \u00d7 void ratio  |  INCLUDED = counted in Total System Storage)")
            y -= 11

            _cs_g = LQ + QW - 250   # gross value right edge
            _cs_n = LQ + QW - 125   # net value right edge
            _cs_i = LQ + QW - 5     # included flag right edge

            # Header row
            _ensure_space(13)
            c.setFillColor(MGRAY)
            c.rect(LQ, y - 13 + 3, QW, 13, fill=1, stroke=0)
            c.setFillColor(NAVY)
            c.setFont(_F_BOLD, 6.8)
            c.drawString(LQ + 5, y - 3, 'Layer')
            c.drawRightString(_cs_g, y - 3, 'Gross (ft\u00b3)')
            c.drawRightString(_cs_n, y - 3, 'Net (ft\u00b3)')
            c.drawRightString(_cs_i, y - 3, 'In Net Total')
            y -= 13

            def stone_row_mt(label, gross, net, included, shade):
                nonlocal y
                _ensure_space(13)
                rh = 13
                if shade:
                    c.setFillColor(LGRAY)
                    c.rect(LQ, y - rh + 3, QW, rh, fill=1, stroke=0)
                c.setFillColor(GRAY)
                c.setFont(_F_REG, 7.5)
                c.drawString(LQ + 5, y - 3, label)
                c.setFillColor(GRAY)
                c.drawRightString(_cs_g, y - 3, f'{gross:,.1f}')
                c.setFillColor(BLACK)
                c.setFont(_F_BOLD, 7.5)
                c.drawRightString(_cs_n, y - 3, f'{net:,.1f}')
                c.setFont(_F_BOLD, 7)
                c.setFillColor(GREEN if included else RED)
                c.drawRightString(_cs_i, y - 3, 'INCLUDED' if included else '\u2014  EXCLUDED')
                c.setStrokeColor(MGRAY)
                c.setLineWidth(0.25)
                c.line(LQ, y - rh + 3, LQ + QW, y - rh + 3)
                y -= rh

            stone_row_mt('Cover / Top',       r['stone_top_gross'],   r['stone_top_net'],   r['stone_top_included'],   shade=False)
            stone_row_mt('Perimeter / Sides', r['stone_perim_gross'], r['stone_perim_net'], r['stone_perim_included'], shade=True)
            stone_row_mt('Base / Bottom',     r['stone_base_gross'],  r['stone_base_net'],  r['stone_base_included'],  shade=False)

            # Total (included layers) row
            _ensure_space(14)
            _gross_sum = r['stone_top_gross'] + r['stone_perim_gross'] + r['stone_base_gross']
            c.setFillColor(LTGRN)
            c.rect(LQ, y - 14 + 3, QW, 14, fill=1, stroke=0)
            c.setFillColor(GREEN)
            c.setFont(_F_BOLD, 7.5)
            c.drawString(LQ + 5, y - 4, 'TOTAL NET STORAGE (INCLUDED LAYERS)')
            c.drawRightString(_cs_g, y - 4, f'{_gross_sum:,.1f}')
            c.drawRightString(_cs_n, y - 4, f"{r['stone_layer_total_net']:,.1f} ft\u00b3")
            y -= 14 + 4

            section_hdr_mt('\u25a0  BILL OF MATERIALS \u2014 AQUACELL (THIS TANK)')
            detail_row_mt('Base Units (3091506)',          str(r['base_units']),       shade=False)
            detail_row_mt('Side Plates (2476600003)',      str(r['side_plates']),      shade=True)
            detail_row_mt('Bottom Plates (2476600001)',    str(r['bottom_plates']),    shade=False)
            detail_row_mt('8-12" Pipe Connectors (2476631200)', str(r['pipe_connectors']), shade=True)
            detail_row_mt('12" Top Adapters (3085857)',   str(r['top_adapters_12']),  shade=False)
            detail_row_mt('16" Top Adapters (2476842000)', str(r['top_adapters_16']), shade=True)
            y -= 5

            # ── Accessories / provided-by-others (this tank) — full one-sheet BOM ──
            section_hdr_mt('\u25a0  ACCESSORIES & PROVIDED BY OTHERS (THIS TANK)')
            _sh = [False]
            def _acc(label, value):
                detail_row_mt(label, value, shade=_sh[0])
                _sh[0] = not _sh[0]
            # Geotextile (always present)
            _acc('Non-Woven Geotextile \u2014 Tank Wrap',
                 f"{r['geoTank_yd2']:,.1f} yd\u00b2  ({r['geoTank']:,.1f} ft\u00b2)")
            _acc('Non-Woven Geotextile \u2014 Stone / Backfill',
                 f"{r['geoStone_yd2']:,.1f} yd\u00b2  ({r['geoStone']:,.1f} ft\u00b2)")
            # Stone backfill (always present)
            _acc('Stone Backfill (#57 or select)',
                 f"{r['stone_yd3']:,.1f} cu yd  ({r['stone_tons']:,.1f} tons)")
            # PT-ROW pre-treatment (if applicable)
            if r.get('ptrow_enabled') and r.get('ptrow_total_crates', 0) > 0:
                _acc('PT-ROW\u2122 Pre-Treatment Crates', f"{r['ptrow_total_crates']:,}")
                _acc('PT-ROW\u2122 Layout', f"{r.get('ptrow_layers', 1)}-layer, {r.get('ptrow_rows', 1)} row(s) x {r.get('ptrow_per_row', 0)} long")
                if r.get('ptrow_woven_yd2', 0) > 0:
                    _acc('PT-ROW\u2122 Woven Monofilament Geotextile', f"{r['ptrow_woven_yd2']:,.1f} yd\u00b2")
            # Biaxial geogrid (if applicable)
            _geogrid_total = (r.get('geogrid_top_yd2', 0) or 0) + (r.get('geogrid_bottom_yd2', 0) or 0)
            if _geogrid_total > 0:
                _detail = []
                if r.get('geogrid_top_yd2', 0) > 0:    _detail.append(f"top {r['geogrid_top_yd2']:,.1f}")
                if r.get('geogrid_bottom_yd2', 0) > 0: _detail.append(f"bot {r['geogrid_bottom_yd2']:,.1f}")
                _suffix = f"  ({', '.join(_detail)})" if _detail else ''
                _acc('Biaxial Geogrid', f"{_geogrid_total:,.1f} yd\u00b2{_suffix}")
            # PVC / geomembrane liner (if applicable)
            if (r.get('liner_total_yd2', 0) or 0) > 0:
                _lscope = []
                if r.get('liner_on_tank'):  _lscope.append('tank')
                if r.get('liner_on_stone'): _lscope.append('stone')
                _lsfx = f"  ({' + '.join(_lscope)})" if _lscope else ''
                _acc('PVC / Geomembrane Liner', f"{r['liner_total_yd2']:,.1f} yd\u00b2{_lsfx}")
            # Large diameter pipe connections (if applicable)
            if (r.get('large_pipe_qty', 0) or 0) > 0:
                _acc('Large Diameter Pipe Connections (18\u201336\u2033)', f"{r['large_pipe_qty']:,} ea")

            # ── Tank notes (this tank only) ──
            _tnotes = (r.get('tank_notes', '') or '').strip()
            if _tnotes:
                y -= 5
                section_hdr_mt('\u25a0  TANK NOTES')
                _ensure_space(13)
                c.setFillColor(BLACK)
                c.setFont(_F_REG, 8)
                _max_w = QW - 12
                for _para in _tnotes.split('\n'):
                    _para = _para.rstrip()
                    if not _para:
                        y -= 6
                        continue
                    _line = ''
                    for _word in _para.split():
                        _test = (_line + ' ' + _word).strip()
                        if c.stringWidth(_test, _F_REG, 8) <= _max_w:
                            _line = _test
                        else:
                            _ensure_space(12)
                            c.setFillColor(BLACK); c.setFont(_F_REG, 8)
                            c.drawString(LQ + 6, y - 3, _line)
                            y -= 12
                            _line = _word
                    if _line:
                        _ensure_space(12)
                        c.setFillColor(BLACK); c.setFont(_F_REG, 8)
                        c.drawString(LQ + 6, y - 3, _line)
                        y -= 12

        c.save()
        buffer.seek(0)

        safe_name = (project_name or 'Project').strip().replace(' ', '_')
        safe_num  = (project_num or '').strip().replace(' ', '_')
        name_part = '_'.join(filter(None, [safe_num, safe_name]))
        return send_file(
            buffer, as_attachment=True,
            download_name=f'AquaCell_MultiTank_Summary_{name_part}_{datetime.datetime.now().strftime("%m%d%Y")}.pdf',
            mimetype='application/pdf'
        )

    except Exception as exc:
        import traceback
        return jsonify({'error': str(exc), 'trace': traceback.format_exc()}), 500


# ══════════════════════════════════════════════════════════════════
#  ROUTE: /multi/download_stage_csvs  —  per-tank stage-storage CSVs (ZIP)
#  One CSV per calculated tank, bundled into a single ZIP. Uses each
#  tank's own config/depths. Not shown on the dashboard or in the PDF.
# ══════════════════════════════════════════════════════════════════
@app.route('/multi/download_stage_csvs', methods=['POST'])
def multi_download_stage_csvs():
    import csv
    import io as _io
    import zipfile
    import re as _re
    try:
        data = request.get_json(force=True)
        tanks_in = data.get('tanks', [])
        if not tanks_in:
            return jsonify({'error': 'No tanks provided'}), 400

        project_name = (data.get('project_name', '') or 'Project').strip()
        try:
            stage_increment_in = int(data.get('stage_increment_in', 12) or 12)
        except (TypeError, ValueError):
            stage_increment_in = 12
        if stage_increment_in <= 0:
            stage_increment_in = 12
        increment_ft = stage_increment_in / 12.0

        def _safe(s, fallback):
            s = _re.sub(r'[^A-Za-z0-9\-_]+', '_', (str(s) or '').strip()).strip('_')
            return s or fallback

        zip_buf = _io.BytesIO()
        used_names = set()
        with zipfile.ZipFile(zip_buf, 'w', zipfile.ZIP_DEFLATED) as zf:
            for idx, t in enumerate(tanks_in):
                calc = calc_tank(t)
                tank_height        = calc['tank_height']
                total_system_depth = calc['total_system_depth']
                tank_bottom_elev   = calc['tank_bottom_elev']
                base_stone         = calc['base_stone']
                cover_stone        = calc['cover_stone']
                tank_storage       = calc['tank_storage']
                stone_storage      = calc['stone_storage']
                config             = calc['config']
                layers             = calc['layers']
                label              = calc.get('tank_label', '') or f'Tank {idx + 1}'

                # Build the stage table (proportional fill across elevation)
                rows = []
                top_of_stone = tank_bottom_elev + tank_height + cover_stone
                current_elev = tank_bottom_elev - base_stone
                while current_elev <= top_of_stone + 0.01:
                    depth_tank  = max(0, min(tank_height, current_elev - tank_bottom_elev))
                    tank_vol    = (depth_tank / tank_height) * tank_storage if tank_height > 0 else 0
                    depth_stone = max(0, min(total_system_depth, current_elev - (tank_bottom_elev - base_stone)))
                    stone_vol   = (depth_stone / total_system_depth) * stone_storage if total_system_depth > 0 else 0
                    rows.append((round(current_elev, 4), round(tank_vol, 2),
                                 round(stone_vol, 2), round(tank_vol + stone_vol, 2)))
                    current_elev += increment_ft

                out = _io.StringIO()
                writer = csv.writer(out)
                writer.writerow(['# AquaCell Stage-Storage Table'])
                writer.writerow([f'# Project: {project_name}'])
                writer.writerow([f'# Tank: {label}'])
                writer.writerow([f'# Configuration: {config}-{layers}  |  Stage Increment: {stage_increment_in} in'])
                writer.writerow([f'# Tank Bottom Elev: {tank_bottom_elev} ft  |  Tank Height: {tank_height} ft'
                                 f'  |  Base Stone: {base_stone} ft  |  Cover Stone: {cover_stone} ft'])
                writer.writerow([f'# AquaCell Tank Storage: {tank_storage} ft3  |  Stone Storage: {stone_storage} ft3'])
                writer.writerow([f'# Generated: {datetime.datetime.now().strftime("%m/%d/%Y %H:%M")}'])
                writer.writerow([])
                writer.writerow(['Elevation (ft)', 'Tank Storage (ft3)', 'Stone Storage (ft3)', 'Total Storage (ft3)'])
                for row in rows:
                    writer.writerow(row)

                # Unique per-tank filename inside the zip
                base = f'{idx + 1:02d}_{_safe(label, "Tank")}_StageStorage'
                name = base + '.csv'
                dup = 2
                while name in used_names:
                    name = f'{base}_{dup}.csv'
                    dup += 1
                used_names.add(name)
                zf.writestr(name, out.getvalue())

        zip_buf.seek(0)
        proj = _safe(project_name, 'Project')
        return send_file(
            zip_buf,
            as_attachment=True,
            download_name=f'AquaCell_MultiTank_StageStorage_{proj}_{datetime.datetime.now().strftime("%m%d%Y")}.zip',
            mimetype='application/zip'
        )
    except Exception as exc:
        import traceback
        return jsonify({'error': str(exc), 'trace': traceback.format_exc()}), 500


# ══════════════════════════════════════════════════════════════════
#  DOWNLOAD PDF  — Technical Summary
# ══════════════════════════════════════════════════════════════════

@app.route('/download_pdf', methods=['POST'])
def download_pdf():

    # ── Collect form fields ──────────────────────────────────────
    project_name      = request.form.get('project_name', 'Project')
    project_num       = request.form.get('project_num', '')
    location          = request.form.get('location', '')
    client            = request.form.get('client', '')
    estimator         = request.form.get('estimator', '')
    estimator_email   = request.form.get('estimator_email', '')
    config            = request.form.get('config', 'SC')
    layers            = int(request.form.get('layers', 3))
    surface_elev      = float(request.form.get('surface_elev', 0) or 0)
    tank_bottom_elev  = float(request.form.get('tank_bottom_elev', 0) or 0)
    traffic_load      = request.form.get('traffic_load', 'HS20')
    known_width       = float(request.form.get('known_width', 0) or 0)
    known_length      = float(request.form.get('known_length', 0) or 0)
    perimeter_stone_width = float(request.form.get('perimeter_stone_width', 1.0) or 1.0)
    cover_stone       = float(request.form.get('cover_stone', 1.0) or 1.0)
    base_stone        = float(request.form.get('base_stone', 0.333) or 0.333)
    stone_void        = float(request.form.get('stone_void', 0.40) or 0.40)
    geoWaste          = int(request.form.get('geoWaste', 10) or 10)
    project_notes     = request.form.get('project_notes', '')
    min_storage       = float(request.form.get('min_storage', 0) or 0)
    include_stage_storage = True   # always included (Report Options removed from UI)
    include_schematic     = True   # always included when a schematic image is supplied
    schematic_image       = request.form.get('schematic_image')
    stage_increment_in    = int(request.form.get('stage_increment_in', 12) or 12)
    shape_mode            = request.form.get('shape_mode', 'rectangle')

    MODULE_WID = 1.9685
    MODULE_LEN = 3.937

    if config == 'SC':
        layer_heights   = SC_LAYER_HEIGHTS
        void_ratio      = 0.95486
        side_multiplier = 1.312336
    else:
        layer_heights   = EX_LAYER_HEIGHTS
        void_ratio      = 0.92633
        side_multiplier = 1.509186351

    tank_height        = layer_heights[layers-1] if layers <= len(layer_heights) else layer_heights[-1]
    total_system_depth = base_stone + tank_height + cover_stone

    # ── Geometry ─────────────────────────────────────────────────
    if shape_mode == 'complex':
        complex_scaled_area = float(request.form.get('complex_scaled_area', 0) or 0)
        complex_tank_perim  = float(request.form.get('complex_tank_perim', 0) or 0)
        complex_known_dim   = float(request.form.get('complex_known_dim', 0) or 0)
        complex_excav_area  = float(request.form.get('complex_excav_area', 0) or 0)
        complex_excav_perim = float(request.form.get('complex_excav_perim', 0) or 0)
        other_dim    = complex_scaled_area / complex_known_dim if complex_known_dim > 0 else 0
        crates_known = math.floor(complex_known_dim / MODULE_WID) if complex_known_dim > 0 else 0
        crates_other = math.floor(other_dim / MODULE_LEN) if other_dim > 0 else 0
        snapped_known = crates_known * MODULE_WID
        snapped_other = crates_other * MODULE_LEN
        complex_gross_area = snapped_known * snapped_other

        # ── Void Space Entry ──────────────────────────────────────
        vs = parse_void_spaces(request.form, perimeter_stone_width, tank_height)
        complex_tank_area = max(0.0, complex_gross_area - vs['total_area'])
        crates_per_layer  = max(0, crates_known * crates_other - vs['total_crates_layer'])
        effective_perim   = complex_tank_perim + (vs['total_perim'] if vs['active'] else 0.0)

        num_crates        = crates_per_layer * layers
        gross_tank_vol    = complex_tank_area * tank_height
        tank_storage      = gross_tank_vol * void_ratio
        tank_perim_calc   = effective_perim
        if complex_excav_area <= 0:
            complex_excav_area = (snapped_known + 2*perimeter_stone_width) * (snapped_other + 2*perimeter_stone_width)
        if complex_excav_perim <= 0:
            complex_excav_perim = complex_tank_perim + 8*perimeter_stone_width
        total_excavation_vol  = complex_excav_area * total_system_depth
        stone_envelope_volume = total_excavation_vol - gross_tank_vol
        void_fill_vol      = vs['fill_vol'] if vs['active'] else 0.0
        stone_storage_env  = max(0.0, stone_envelope_volume - void_fill_vol)
        total_stone_storage   = stone_storage_env * stone_void
        total_storage         = tank_storage + total_stone_storage
        geoTank  = round((2*complex_tank_area + effective_perim*tank_height) * (1 + geoWaste/100.0), 1)
        geoStone = round((2*complex_excav_area + complex_excav_perim*total_system_depth) * (1 + geoWaste/100.0), 1)
        geoTotal = round(geoTank + geoStone, 1)
        used_perimeter = effective_perim
        tank_width     = round(snapped_known, 2)
        tank_length    = round(snapped_other, 2)
    else:
        crates_wide = math.floor(known_width / MODULE_WID)
        crates_long = math.floor(known_length / MODULE_LEN)
        tank_width  = crates_wide * MODULE_WID
        tank_length = crates_long * MODULE_LEN
        num_crates     = crates_wide * crates_long * layers
        gross_tank_vol = num_crates * (MODULE_WID * MODULE_LEN * tank_height / layers)
        tank_storage   = gross_tank_vol * void_ratio
        outer_width  = tank_width  + 2*perimeter_stone_width
        outer_length = tank_length + 2*perimeter_stone_width
        total_excavation_vol  = outer_width * outer_length * total_system_depth
        stone_envelope_volume = total_excavation_vol - gross_tank_vol
        total_stone_storage   = stone_envelope_volume * stone_void
        total_storage         = tank_storage + total_stone_storage
        used_perimeter  = 2 * (tank_width + tank_length)
        tank_perim_calc = used_perimeter
        geoTank  = round((2*tank_width*tank_length + used_perimeter*tank_height) * (1 + geoWaste/100.0), 1)
        geoStone = round((outer_width*outer_length*2 + outer_width*total_system_depth*2 + outer_length*total_system_depth*2) * (1 + geoWaste/100.0), 1)
        geoTotal = round(geoTank + geoStone, 1)
        complex_tank_area = complex_tank_perim = complex_excav_area = complex_excav_perim = None
        complex_scaled_area = complex_known_dim = 0.0
        complex_gross_area  = None
        crates_known = crates_wide   # alias for display
        crates_other = crates_long   # alias for display
        vs                  = dict(_VOID_INERT)
        void_fill_vol       = 0.0

    stone_envelope_with_overage = stone_envelope_volume * 1.10

    if shape_mode == 'complex':
        excav_area_for_layers = complex_excav_area
        tank_footprint        = complex_tank_area
    else:
        excav_area_for_layers = outer_width * outer_length
        tank_footprint        = tank_width * tank_length

    # Entire void footprint excluded from Perimeter stone layer (no credit)
    _void_area_layers = vs['total_area'] if vs['active'] else 0.0
    stone_top_gross      = round(excav_area_for_layers * cover_stone, 1)
    stone_top_net        = round(stone_top_gross * stone_void, 1)
    stone_perim_gross    = round((excav_area_for_layers - tank_footprint - _void_area_layers) * tank_height, 1)
    stone_perim_net      = round(stone_perim_gross * stone_void, 1)
    stone_base_gross     = round(excav_area_for_layers * base_stone, 1)
    stone_base_net       = round(stone_base_gross * stone_void, 1)
    void_fill_ft3 = round(void_fill_vol, 1) if vs['active'] else 0.0
    void_fill_yd3 = round(void_fill_ft3 / 27, 2)

    # ── Stone layer net-storage inclusion toggles ──────────────────
    # JS sends '1' (included) or '0' (excluded) for each layer.
    # Gross volumes are always preserved for purchase/coordination.
    stone_top_included   = request.form.get('stone_top_included',   '1') == '1'
    stone_perim_included = request.form.get('stone_perim_included', '1') == '1'
    stone_base_included  = request.form.get('stone_base_included',  '1') == '1'

    stone_top_net_pdf   = stone_top_net   if stone_top_included   else 0.0
    stone_perim_net_pdf = stone_perim_net if stone_perim_included else 0.0
    stone_base_net_pdf  = stone_base_net  if stone_base_included  else 0.0
    stone_layer_total_net = round(stone_top_net_pdf + stone_perim_net_pdf + stone_base_net_pdf, 1)

    # Adjust total_stone_storage and total_storage to match toggled selection
    total_stone_storage   = stone_layer_total_net
    total_storage         = round(tank_storage + total_stone_storage, 1)

    # Stage storage
    stage_storage_lines = []
    if include_stage_storage:
        increment_ft = stage_increment_in / 12.0
        top_of_stone = tank_bottom_elev + tank_height + cover_stone
        current_elev = tank_bottom_elev - base_stone
        while current_elev <= top_of_stone + 0.01:
            depth_in_tank  = max(0, min(tank_height, current_elev - tank_bottom_elev))
            tank_vol  = (depth_in_tank / tank_height) * tank_storage if tank_height > 0 else 0
            depth_in_stone = max(0, min(total_system_depth, current_elev - (tank_bottom_elev - base_stone)))
            stone_vol = (depth_in_stone / total_system_depth) * total_stone_storage if total_system_depth > 0 else 0
            stage_storage_lines.append((
                round(current_elev, 2),
                round(tank_vol, 1),
                round(stone_vol, 1),
                round(tank_vol + stone_vol, 1)
            ))
            current_elev += increment_ft

    # Cover / load
    cover_depth = round(surface_elev - (tank_bottom_elev + tank_height), 2)
    if traffic_load == 'H10':
        min_cover_req = 1.0
    elif traffic_load == 'HS20':
        min_cover_req = 1.5 if config == 'SC' else 1.33
    elif traffic_load == 'HS25':
        min_cover_req = 2.5 if config == 'SC' else 1.83
    else:
        min_cover_req = 1.0
    max_cover_req   = 14.4 if config == 'SC' else 26.2
    cover_status    = 'PASS' if cover_depth >= min_cover_req else 'FAIL'
    max_cov_status  = 'PASS' if cover_depth <= max_cover_req else 'FAIL'
    dead_load_psi   = round(cover_stone * 120 / 144, 2)
    max_compressive = 70 if config == 'SC' else 100
    fos_dead        = round(max_compressive / dead_load_psi, 2) if dead_load_psi > 0 else None
    fos_dl_status   = 'PASS' if fos_dead and fos_dead >= 1.95 else 'FAIL'
    ll_psi, _, fos_live_load, _ = calc_live_load_fos(traffic_load, cover_depth, config)
    fos_ll_status   = 'PASS' if fos_live_load and fos_live_load >= 1.75 else 'FAIL'
    total_pressure  = round((ll_psi or 0) + dead_load_psi, 3)
    storage_status  = 'PASS' if min_storage > 0 and total_storage >= min_storage else ('FAIL' if min_storage > 0 else None)

    generated_str = datetime.datetime.now().strftime('%m/%d/%Y %H:%M')
    logo_path     = os.path.join(app.static_folder, 'Wavin logo white.png')
    traffic_map   = {'H10': 'H-10', 'HS20': 'HS-20', 'HS25': 'HS-25'}
    tl_label      = traffic_map.get(traffic_load, traffic_load)
    stone_void_pct = int(round(stone_void * 100))

    # ── Page count ───────────────────────────────────────────────
    total_pages = 1
    if include_stage_storage and stage_storage_lines:
        rows_pp = int((PH - 110) / 13)
        total_pages += max(1, math.ceil(len(stage_storage_lines) / rows_pp))
    if include_schematic and schematic_image:
        total_pages += 1

    # ════════════════════════════════════════════════════════════
    #  BUILD PDF
    # ════════════════════════════════════════════════════════════
    buffer = io.BytesIO()
    c = _FootnoteCanvas(buffer, pagesize=letter, on_bar=True,
                        footnote=_sc_extended_footnote([{'config': config, 'layers': layers}]))

    # ─────────────────────────────────────────────────────────
    #  PAGE 1 — Technical Summary (NO disclaimer here)
    # ─────────────────────────────────────────────────────────
    y = _draw_page1_header(c, logo_path, project_name, project_num, location, client, estimator, generated_str)

    # shared column anchors used by backfill table below
    C_LAYER   = LM + 5
    COL_NET_W = 110
    C_NET_R   = LM + CW - 5

    # ── SECTION 1: Storage Summary ────────────────────────────
    y = _section_header(c, y, '■  STORAGE SUMMARY')

    if min_storage > 0:
        y = _kv_row_colored(c, y, 'Minimum Required Storage Volume',
                            f'{min_storage:,.1f} ft³', storage_status or 'FAIL', shade=False)
    y = _kv_row(c, y, 'AquaCell Tank Storage  (crate void space)', f'{tank_storage:,.1f} ft³', shade=True)
    y = _kv_row(c, y, 'Stone Backfill Storage  (included layers net storage)', f'{total_stone_storage:,.1f} ft³', shade=False)
    y = _highlight_row(c, y, 'Total System Storage', f'{total_storage:,.1f} ft³',
                       bg=LTBLUE, fg=BLUE)
    y -= 5

    # ── SECTION 2: System Configuration ──────────────────────
    y = _section_header(c, y, '■  SYSTEM CONFIGURATION')

    config_label = f'AquaCell {config} — {"Standard" if config == "SC" else "Extra Strong (EX)"}'
    y = _kv_row(c, y, 'Configuration', config_label, shade=False)
    y = _kv_row(c, y, 'Number of Layers', str(layers), shade=True)

    if shape_mode == 'complex':
        y = _kv_row(c, y, 'Shape Mode', 'Complex Shape', shade=False)
        y = _kv_row(c, y, 'Scaled Plan Area', f'{complex_scaled_area} ft²', shade=True)
        y = _kv_row(c, y, 'Scaled Tank Perimeter', f'{complex_tank_perim} ft', shade=False)
        y = _kv_row(c, y, 'Known Dimension (from plans)', f'{complex_known_dim} ft', shade=True)
        derived = round(complex_scaled_area / complex_known_dim, 2) if complex_known_dim > 0 else 0
        y = _kv_row(c, y, 'Derived Dimension', f'{derived} ft', shade=False)
        y = _kv_row(c, y,
                    'Real-World Snapped Tank',
                    f'{tank_width} ft × {tank_length} ft  (= {round(complex_gross_area,1)} ft²)',
                    shade=True)
        if vs['active']:
            y = _kv_row(c, y,
                        f"Void Spaces ({len(vs['voids'])} — snapped UP to whole crates)",
                        f"−{round(vs['total_area'],1)} ft²  |  +{round(vs['total_perim'],1)} ft perimeter  |  −{vs['total_crates_layer']} crates/layer",
                        val_color=AMBER, shade=False)
            y = _kv_row(c, y, 'Net Tank Area (after voids)',
                        f'{round(complex_tank_area,1)} ft²', shade=True)
            y = _kv_row(c, y, 'Void Fill (by others — no storage credit)',
                        f'{round(void_fill_vol,1):,.1f} ft³  ({round(void_fill_vol/27,2):,.2f} yd³)',
                        val_color=AMBER, shade=False)
            y = _kv_row(c, y, 'Excavation Envelope Area', f'{round(complex_excav_area,1)} ft²', shade=True)
            y = _kv_row(c, y, 'Excavation Envelope Perimeter', f'{round(complex_excav_perim,1)} ft', shade=False)
        else:
            y = _kv_row(c, y, 'Excavation Envelope Area', f'{round(complex_excav_area,1)} ft²', shade=False)
            y = _kv_row(c, y, 'Excavation Envelope Perimeter', f'{round(complex_excav_perim,1)} ft', shade=True)
    else:
        y = _kv_row(c, y, 'Shape Mode', 'Rectangle', shade=False)
        y = _kv_row(c, y,
                    'Snapped Tank Dimensions',
                    f'{round(tank_width,2)} ft × {round(tank_length,2)} ft × {round(tank_height,2)} ft',
                    shade=True)
        y = _kv_row(c, y, 'Tank Footprint Area', f'{round(tank_width*tank_length,1)} ft²', shade=False)
        y = _kv_row(c, y, 'Tank Perimeter', f'{round(used_perimeter,2)} ft', shade=True)

    y = _kv_row(c, y, 'Tank Height', f'{round(tank_height,3)} ft  ({round(tank_height*12,2)} in)', shade=False)
    y = _kv_row(c, y, 'Total System Depth  (base stone + tank + cover stone)',
                f'{round(total_system_depth,3)} ft  ({round(total_system_depth*12,1)} in)', shade=True)
    y = _kv_row(c, y, 'Perimeter Stone Width', f'{perimeter_stone_width} ft', shade=False)
    y = _kv_row(c, y, 'Cover Stone Depth', f'{cover_stone} ft', shade=True)
    y = _kv_row(c, y, 'Base Stone Depth', f'{base_stone} ft', shade=False)
    y -= 5

    # ── SECTION 3: Cover & Load Verification ─────────────────
    y = _section_header(c, y, '■  COVER & LOAD VERIFICATION')

    y = _sub_label(c, y, 'ELEVATIONS')
    y = _kv_row(c, y, 'Surface Elevation', f'{surface_elev} ft', shade=False)
    y = _kv_row(c, y, 'Tank Bottom Elevation', f'{tank_bottom_elev} ft', shade=True)
    y = _kv_row(c, y, 'Tank Top Elevation', f'{round(tank_bottom_elev + tank_height, 2)} ft', shade=False)

    y = _sub_label(c, y, 'COVER DEPTH')
    y = _kv_row_colored(c, y, f'Actual Cover Depth  (min req. {min_cover_req} ft)',
                        f'{cover_depth} ft', cover_status, shade=True)

    y = _sub_label(c, y, f'LIVE LOAD  ({tl_label} — ASTM F2787 2V:1H Distribution,  m=1.2, IM=24.75%, LLDF=1.15)')
    y = _kv_row(c, y, 'Factored Live Load Pressure', f'{ll_psi if ll_psi else "—"} psi', shade=True)
    y = _kv_row(c, y, 'Total Pressure  (LL + DL)', f'{total_pressure} psi', shade=False)
    y = _kv_row(c, y, f'Max Compressive Strength  ({config})', f'{max_compressive} psi', shade=True)
    y = _kv_row_colored(c, y, 'Factor of Safety — Live Load  (min recommended 1.75)',
                        str(fos_live_load if fos_live_load else '—'), fos_ll_status, shade=False)
    y -= 5

    # ── SECTION 4: Stone Backfill ─────────────────────────────
    y = _section_header(c, y, '■  STONE BACKFILL  (provided by others — coordination estimates only)')

    y = _sub_label(c, y, f'STORAGE BY LAYER  (stone void ratio = {stone_void_pct}%  |  net = gross × void ratio  |  INCLUDED = counted in Total System Storage)')

    # Column anchors for 4-column stone table
    C_STN_LAYER = LM + 5
    C_STN_GROSS_R = LM + CW - 215
    C_STN_NET_R   = LM + CW - 105
    C_STN_INC_R   = LM + CW - 5
    COL_W_NUM = 100
    COL_W_INC = 90

    y = _table_header(c, y, [
        ('Layer',             C_STN_LAYER,              160,       'left'),
        ('Gross (ft³)',       C_STN_GROSS_R - COL_W_NUM, COL_W_NUM, 'right'),
        ('Net (ft³)',         C_STN_NET_R   - COL_W_NUM, COL_W_NUM, 'right'),
        ('In Net Total',      C_STN_INC_R   - COL_W_INC, COL_W_INC, 'right'),
    ])

    def _stone_row(y, label, gross, net, included, shade):
        inc_text  = 'INCLUDED' if included else '—  EXCLUDED'
        inc_color = GREEN         if included else RED
        y = _table_row(c, y, [
            (label,           C_STN_LAYER,              160,       'left',  False, None),
            (f'{gross:,.1f}', C_STN_GROSS_R - COL_W_NUM, COL_W_NUM, 'right', False, GRAY),
            (f'{net:,.1f}',   C_STN_NET_R   - COL_W_NUM, COL_W_NUM, 'right', False, None),
            (inc_text,        C_STN_INC_R   - COL_W_INC, COL_W_INC, 'right', True,  inc_color),
        ], shade=shade)
        return y

    y = _stone_row(y, 'Cover / Top',     stone_top_gross,   stone_top_net,   stone_top_included,   shade=False)
    y = _stone_row(y, 'Perimeter / Sides', stone_perim_gross, stone_perim_net, stone_perim_included, shade=True)
    y = _stone_row(y, 'Base / Bottom',   stone_base_gross,  stone_base_net,  stone_base_included,  shade=False)
    y = _table_total_row(c, y, [
        ('TOTAL NET STORAGE (INCLUDED LAYERS)',    C_STN_LAYER,              160,       'left'),
        (f'{stone_top_gross + stone_perim_gross + stone_base_gross:,.1f}',
                                                   C_STN_GROSS_R - COL_W_NUM, COL_W_NUM, 'right'),
        (f'{stone_layer_total_net:,.1f} ft³',      C_STN_NET_R   - COL_W_NUM, COL_W_NUM, 'right'),
        ('',                                       C_STN_INC_R   - COL_W_INC, COL_W_INC, 'right'),
    ], bg=LTGRN, fg=GREEN)
    if vs['active']:
        y = _kv_row(c, y,
                    'VOID FILL REQUIRED — by others (no storage credit)',
                    f'{void_fill_ft3:,.1f} ft³  ({void_fill_yd3:,.2f} yd³)',
                    val_color=AMBER, shade=True)
    y -= 5

    # ── SECTION 5: Project Notes ──────────────────────────────
    if project_notes.strip():
        y = _section_header(c, y, '■  PROJECT NOTES / SPECIAL INSTRUCTIONS / ASSUMPTIONS')
        c.setFont(_F_REG, 7.5)
        c.setFillColor(BLACK)
        max_note_w = CW - 10
        note_words = project_notes.split()
        note_line  = ''
        for word in note_words:
            test = (note_line + ' ' + word).strip()
            if c.stringWidth(test, _F_REG, 7.5) <= max_note_w:
                note_line = test
            else:
                if y < 80:
                    break
                c.drawString(LM + 5, y - 3, note_line)
                y -= 12
                note_line = word
        if note_line and y >= 80:
            c.drawString(LM + 5, y - 3, note_line)
            y -= 12

    _draw_footer(c, 1, total_pages, project_name, generated_str)

    # ─────────────────────────────────────────────────────────
    #  STAGE STORAGE PAGES
    # ─────────────────────────────────────────────────────────
    page_num = 1
    if include_stage_storage and stage_storage_lines:
        page_num += 1
        c.showPage()
        y = _draw_subsequent_header(c, logo_path, project_name, generated_str,
                                    f'Stage Storage Table — {stage_increment_in}-Inch Increments')
        y -= 6

        # Stage storage table — 4 columns, all spanning full CW
        # Pin right edges relative to LM + CW
        SS_RE   = LM + CW - 5           # rightmost edge
        SS_W    = 100                    # width of each numeric column
        SS_GAP  = 8                      # gap between columns

        # Column right edges (right to left)
        C4_R = SS_RE                          # Total Storage
        C3_R = C4_R - SS_W - SS_GAP          # Stone Storage
        C2_R = C3_R - SS_W - SS_GAP          # Tank Storage
        # Elevation label is left-aligned from LM+5

        y = _table_header(c, y, [
            ('Elevation (ft)',      C_LAYER, 120, 'left'),
            ('Tank Storage (ft³)',  C2_R - SS_W, SS_W, 'right'),
            ('Stone Storage (ft³)', C3_R - SS_W, SS_W, 'right'),
            ('Total Storage (ft³)', C4_R - SS_W, SS_W, 'right'),
        ])

        for i, (elev, tank_v, stone_v, total_v) in enumerate(stage_storage_lines):
            if y < 55:
                _draw_footer(c, page_num, total_pages, project_name, generated_str)
                page_num += 1
                c.showPage()
                y = _draw_subsequent_header(c, logo_path, project_name, generated_str,
                                            f'Stage Storage Table — {stage_increment_in}-Inch Increments (continued)')
                y -= 6
                y = _table_header(c, y, [
                    ('Elevation (ft)',      C_LAYER, 120, 'left'),
                    ('Tank Storage (ft³)',  C2_R - SS_W, SS_W, 'right'),
                    ('Stone Storage (ft³)', C3_R - SS_W, SS_W, 'right'),
                    ('Total Storage (ft³)', C4_R - SS_W, SS_W, 'right'),
                ])
            y = _table_row(c, y, [
                (f'{elev:.2f}',    C_LAYER,    120,  'left',  False, None),
                (f'{tank_v:.1f}',  C2_R - SS_W, SS_W, 'right', False, None),
                (f'{stone_v:.1f}', C3_R - SS_W, SS_W, 'right', False, None),
                (f'{total_v:.1f}', C4_R - SS_W, SS_W, 'right', True,  BLUE),
            ], shade=(i % 2 == 1))

        _draw_footer(c, page_num, total_pages, project_name, generated_str)

    # ─────────────────────────────────────────────────────────
    #  SCHEMATIC PAGE  (disclaimer lives at the bottom here)
    # ─────────────────────────────────────────────────────────
    if include_schematic and schematic_image:
        page_num += 1
        c.showPage()
        y = _draw_subsequent_header(c, logo_path, project_name, generated_str,
                                    'Conceptual Plan View / Section Schematic')
        y -= 10

        # Disclaimer anchored just above the footer (footer = 30 pts tall)
        footer_top  = 30
        disc_gap    = 6       # gap between disclaimer box and footer
        # measure disclaimer height first (word-wrap at same settings)
        font_sz   = 6.5
        line_h    = 9
        pad       = 7
        max_disc_w = CW - pad * 2
        disc_text = (
            "DISCLAIMER: This calculator provides preliminary, conceptual estimates only and is not a "
            "stamped engineering design. Wavin's assistance in sizing or product selection is advisory "
            "and does not constitute design responsibility or guarantee system performance. The Engineer "
            "of Record (EoR) is solely responsible for verifying all design parameters and site "
            "conditions, including hydrology, structural requirements, soils, environmental factors, and "
            "integration with the overall stormwater system. AquaCell dimensions and assumptions "
            "(including usable storage and unit base areas) follow published product data. "
            "FINAL LAYOUTS, CAPACITIES, AND INSTALLATION DEPTHS MUST BE CONFIRMED BY A LICENSED "
            "PROFESSIONAL ENGINEER using project-specific plans (grading, pipe sizes and materials, "
            "invert elevations, loading conditions, and applicable codes/standards)."
        )
        c.setFont(_F_REG, font_sz)
        d_words = disc_text.split()
        d_lines = []
        cur = ''
        for w in d_words:
            test = (cur + ' ' + w).strip()
            if c.stringWidth(test, _F_REG, font_sz) <= max_disc_w:
                cur = test
            else:
                if cur:
                    d_lines.append(cur)
                cur = w
        if cur:
            d_lines.append(cur)
        disc_box_h = len(d_lines) * line_h + pad * 2
        disc_bottom = footer_top + disc_gap
        disc_top    = disc_bottom + disc_box_h

        # Image fills space above disclaimer
        avail_h = y - disc_top - 6
        if avail_h > 60:
            try:
                image_data = base64.b64decode(schematic_image.split(',')[1])
                img = ImageReader(BytesIO(image_data))
                c.drawImage(img, LM, disc_top + 6, width=CW, height=avail_h,
                            preserveAspectRatio=True, mask='auto')
            except Exception:
                c.setFont(_F_REG, 9)
                c.setFillColor(GRAY)
                c.drawString(LM, y - 30, 'Schematic image could not be rendered.')

        # Draw disclaimer at bottom
        _draw_disclaimer_block(c, disc_bottom)

        _draw_footer(c, page_num, total_pages, project_name, generated_str)

    c.save()
    buffer.seek(0)
    safe_name = (project_name or 'Project').strip().replace(' ', '_')
    return send_file(buffer, as_attachment=True,
                     download_name=f'AquaCell_Summary_{safe_name}_{datetime.datetime.now().strftime("%m%d%Y")}.pdf',
                     mimetype='application/pdf')




# ══════════════════════════════════════════════════════════════════
#  DOWNLOAD SINGLE-TANK DXF  —  computed module-grid CAD export (v2)
#  Rectangular footprint only. Complex-shape tanks are out of scope
#  for this version.
#
#  v2 adds a plot-ready 24x36 paper-space sheet on top of the v1 model
#  space drawing: the Wavin title block (imported from the template DXF
#  in static/cad/), a plan-view viewport and a cross-section viewport,
#  each at the largest standard engineering scale that fits its area of
#  the sheet, and a page setup that names AutoCAD's built-in PDF plotter
#  so "Plot to PDF" is a one-click job for the recipient.
#
#  Model space stays 1:1 in feet. Only the annotation (text, dimension
#  text, arrowheads) is sized from the chosen plot scale so it prints at
#  a readable height; the tank geometry itself is never scaled.
# ══════════════════════════════════════════════════════════════════

_DXF_MODULE_WID = 1.9685
_DXF_MODULE_LEN = 3.937

# Cumulative stack height (ft) for N layers — identical to the layer_heights
# tables used everywhere else in this app (download_pdf, the main calculate
# route, and the LAYER_HT table in index.html's client-side schematic).
_DXF_LAYER_HEIGHTS = {
    'SC': SC_LAYER_HEIGHTS,
    'EX': EX_LAYER_HEIGHTS,
}

_DXF_VOID_RATIO = {'SC': 0.95486, 'EX': 0.92633}

_DXF_DISCLAIMER = (
    "DISCLAIMER: This is a computed conceptual layout only, not a stamped "
    "construction drawing. Native AquaCell DWG detail sheets remain the "
    "manufacturer source of truth for module, plate, and connector geometry. "
    "The Engineer of Record must verify all design parameters and site "
    "conditions before use."
)

# ── Sheet / plot settings ──────────────────────────────────────────
# These mirror the page setup stored in the title block template so the
# layout opens against a paper size AutoCAD's PDF plotter knows by name:
# "ARCH D (24.00 x 36.00 Inches)", rotated 90° to landscape. Margins are the
# template's own (5 mm on the 24" edges, 17 mm on the 36" edges).
_DXF_SHEET_LAYOUT_NAME = 'AquaCell 24x36'
_DXF_SHEET_PAPER_IN    = (24.0, 36.0)   # unrotated (portrait) paper size, inches
_DXF_SHEET_ROTATION    = 1              # 90° CCW → 36" wide x 24" tall on screen/paper
_DXF_SHEET_MARGINS_MM  = (17.0, 5.0, 17.0, 5.0)   # top, right, bottom, left of the unrotated paper
_DXF_SHEET_DEVICE      = 'AutoCAD PDF (General Documentation).pc3'
_DXF_SHEET_STYLE_SHEET = 'DWF Virtual Pens.ctb'
_DXF_SHEET_PLOT_FLAGS  = 672   # PlotPlotStyles | PrintLineweights | DrawViewportsFirst (as stored in the template)
_DXF_SHEET_PLOT_TYPE   = 5     # plot the layout (paper) extents

# VIEWPORT flag bit 14 (16384): zoom locking. Used as a literal because ezdxf
# has exposed it under two names (VSF_LOCK_ZOOM / VSF_VIEWPORT_ZOOM_LOCKING)
# across versions.
_DXF_VIEWPORT_LOCK_ZOOM = 16384

_DXF_TITLEBLOCK_PATH  = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                     'static', 'cad', 'CRATE_CALC_DXF_EXPORT_TEMPLATE_00.dxf')
_DXF_TITLEBLOCK_BLOCK = 'AQUACELL_TITLEBLOCK_24X36'
_DXF_SHEET_BORDER_GAP_IN = 0.2   # gap between the printable-area edge and the template border

# Standard engineering scales (feet per paper inch). Each viewport gets the
# largest one — i.e. the first in this list — at which its content fits.
_DXF_STD_SCALES_FT_PER_IN = (5, 10, 20, 30, 40, 50, 60, 80, 100, 150, 200)

# Printed annotation sizes, in paper inches. Model-space text and dimension
# sizes are these values multiplied by the chosen scale (ft per inch).
_DXF_PAPER_TEXT_IN       = 0.10
_DXF_PAPER_TEXT_SMALL_IN = 0.08
_DXF_PAPER_CAPTION_IN    = 0.16
_DXF_PAPER_DIM_TEXT_IN   = 0.10
_DXF_PAPER_DIM_ARROW_IN  = 0.10
_DXF_TEXT_WIDTH_FACTOR   = 1.00   # average glyph width / height, for extent estimates.
                                  # Measured against Liberation Sans / DejaVu Sans (Arial-
                                  # compatible substitutes for the template's Nunito) on
                                  # representative title-block and label strings: real
                                  # width/height ratios ran 0.75-0.96, worst case on short
                                  # all-caps strings like "HEATH DUGGAN" (0.96). 1.00 keeps
                                  # a margin above that measured worst case — the failure
                                  # mode of underestimating (silent text overlap in AutoCAD,
                                  # as happened with the old 0.80 factor on the LAYOUT field
                                  # and the cross-section title) is worse than the cost of
                                  # occasionally picking a more conservative scale.

# Cross-section: vertical axis is to scale; the horizontal width is a fixed
# representative width ON PAPER (matches the "CROSS-SECTION (NOT TO SCALE)"
# convention used by this app's other schematic diagrams).
_DXF_SECTION_WIDTH_IN  = 1.5
_DXF_SECTION_COLUMN_IN = 9.0    # sheet column reserved for the section view
_DXF_VIEW_PAD_IN       = 0.4    # padding between title block border and viewports
_DXF_VIEW_FIT_SLACK_IN = 0.3    # content must fit the viewport with this much room
_DXF_CAPTION_BAND_IN   = 0.7    # strip under each viewport for its title/scale


def _dxf_text_w(text, height):
    """Rough printed width of a single-line TEXT entity (drawing units)."""
    return len(text) * height * _DXF_TEXT_WIDTH_FACTOR


def _dxf_scale_label(scale_ft_per_in, standard=True):
    label = f'1" = {scale_ft_per_in:g}\''
    return label if standard else f'{label} (NON-STANDARD, FIT TO SHEET)'


def _dxf_dimstyle(doc, name, scale_ft_per_in):
    """Dimension style sized so text and arrowheads print at the standard
    paper heights at the given plot scale."""
    if name in doc.dimstyles:
        return doc.dimstyles.get(name)
    s = scale_ft_per_in
    dimstyle = doc.dimstyles.new(name)
    dimstyle.dxf.dimtxt = _DXF_PAPER_DIM_TEXT_IN * s    # text height, ft
    dimstyle.dxf.dimasz = _DXF_PAPER_DIM_ARROW_IN * s   # arrow size, ft
    dimstyle.dxf.dimexe = 0.06 * s   # extension line extension, ft
    dimstyle.dxf.dimexo = 0.06 * s   # extension line offset, ft
    dimstyle.dxf.dimgap = 0.04 * s   # gap between dimension line and text, ft
    dimstyle.dxf.dimdec = 2          # decimal places
    dimstyle.dxf.dimdsep = 46        # '.' decimal separator (ezdxf's default is ',')
    dimstyle.dxf.dimtad = 1          # text above dimension line
    return dimstyle


def _dxf_pick_scale(geometry_fn, box_w_in, box_h_in):
    """Return (scale, geometry, is_standard) for the largest standard scale at
    which the content described by geometry_fn(scale) fits a box_w_in x
    box_h_in viewport. geometry_fn returns a dict with model-space extents
    x0/y0/x1/y1 (ft) for the annotation sizes that scale implies.

    If no standard scale fits (a pathological footprint such as 2 ft x
    4,000 ft is still under the module cap), fall back to the smallest
    multiple of 10 ft/in that does fit, so the sheet is never silently
    clipped. The caption and title block then say the scale is non-standard.
    """
    def fits(geo, s):
        return ((geo['x1'] - geo['x0']) / s <= box_w_in
                and (geo['y1'] - geo['y0']) / s <= box_h_in)

    for s in _DXF_STD_SCALES_FT_PER_IN:
        geo = geometry_fn(s)
        if fits(geo, s):
            return s, geo, True
    s = _DXF_STD_SCALES_FT_PER_IN[-1]
    for _ in range(12):
        geo = geometry_fn(s)
        if fits(geo, s):
            return s, geo, False
        required = max((geo['x1'] - geo['x0']) / box_w_in,
                       (geo['y1'] - geo['y0']) / box_h_in)
        s = max(s + 10, int(math.ceil(required / 10.0)) * 10)
    return s, geometry_fn(s), False


def _dxf_stack_labels(items, text_height):
    """Place right-hand section labels top down. `items` is an iterable of
    (anchor_elev, text, layer); the result is a list of (y, text, layer)
    with each label centred on its anchor line unless the label above it
    forces it lower, so two lines closer together than a text height
    (a 4" base stone, an inverted surface) never overprint."""
    placed = []
    prev_y = None
    for elev, text, layer in sorted(items, key=lambda item: -item[0]):
        y = elev - text_height / 2.0
        if prev_y is not None and y > prev_y - text_height * 1.3:
            y = prev_y - text_height * 1.3
        placed.append((y, text, layer))
        prev_y = y
    return placed


def _dxf_titleblock_template():
    """Load the title block template DXF and measure it.

    The template (drawn by Wavin's European team, so in millimetres) carries
    the full 24x36 sheet border, title strip, logo linework and the eight
    fill-in ATTDEFs in MODEL space. Returns the entities to import plus the
    border box, the top edge of the title strip, and each attribute's cell
    width so long values can be shrunk to fit their box.
    """
    tpl = ezdxf.readfile(_DXF_TITLEBLOCK_PATH)
    msp = tpl.modelspace()
    # IMAGE entities are deliberately excluded: a DXF can only reference a
    # raster file by path, which does not travel with the export.
    entities = list(msp.query('LINE ARC CIRCLE HATCH MTEXT ATTDEF'))
    lines = [e for e in entities if e.dxftype() == 'LINE']
    xs = [c for ln in lines for c in (ln.dxf.start.x, ln.dxf.end.x)]
    ys = [c for ln in lines for c in (ln.dxf.start.y, ln.dxf.end.y)]
    x0, x1, y0, y1 = min(xs), max(xs), min(ys), max(ys)
    bw, bh = x1 - x0, y1 - y0

    # Top edge of the title strip: the highest full-width horizontal line
    # that is not the sheet border itself.
    strip_top = None
    for ln in lines:
        if abs(ln.dxf.start.y - ln.dxf.end.y) < 1e-6 and abs(ln.dxf.start.x - ln.dxf.end.x) >= 0.9 * bw:
            y = ln.dxf.start.y
            if y0 + 1.0 < y < y1 - 1.0 and (strip_top is None or y > strip_top):
                strip_top = y
    if strip_top is None:
        strip_top = y0 + 0.15 * bh

    # Each attribute's cell width: distance from its insert point to the
    # nearest vertical line to its right on the same row.
    cells = {}
    attdef_x = {}
    for a in (e for e in entities if e.dxftype() == 'ATTDEF'):
        ax, ay = a.dxf.insert.x, a.dxf.insert.y
        attdef_x[a.dxf.tag] = ax
        right = x1
        for ln in lines:
            if abs(ln.dxf.start.x - ln.dxf.end.x) < 1e-6:
                lx = ln.dxf.start.x
                lo, hi = sorted((ln.dxf.start.y, ln.dxf.end.y))
                if ax + 1.0 < lx < right and lo <= ay <= hi:
                    right = lx
        cells[a.dxf.tag] = right - ax

    return {
        'doc': tpl, 'entities': entities,
        'x0': x0, 'y0': y0, 'x1': x1, 'y1': y1,
        'strip_top': strip_top, 'cells': cells, 'attdef_x': attdef_x,
    }


def _dxf_titleblock_placement(tb, printable_w_in, printable_h_in):
    """Scale factor (paper inches per template unit) and insert point that
    centre the template border inside the printable area, plus the content
    box (paper inches) left above the title strip for the drawing views."""
    bw, bh = tb['x1'] - tb['x0'], tb['y1'] - tb['y0']
    k = min((printable_w_in - 2 * _DXF_SHEET_BORDER_GAP_IN) / bw,
            (printable_h_in - 2 * _DXF_SHEET_BORDER_GAP_IN) / bh)
    ox = (printable_w_in - bw * k) / 2.0
    oy = (printable_h_in - bh * k) / 2.0
    content = (ox, oy + (tb['strip_top'] - tb['y0']) * k, ox + bw * k, oy + bh * k)
    return k, ox, oy, content


def _dxf_fit_attrib(attrib, max_width_in):
    """Shrink (then truncate) an ATTRIB's text so it stays inside its cell."""
    text = attrib.dxf.text or ''
    if not text:
        return
    est = _dxf_text_w(text, attrib.dxf.height)
    if est <= max_width_in:
        return
    factor = max_width_in / est
    if factor >= 0.6:
        attrib.dxf.width = factor
        return
    attrib.dxf.width = 0.6
    max_chars = max(1, int(max_width_in / (attrib.dxf.height * _DXF_TEXT_WIDTH_FACTOR * 0.6)))
    attrib.dxf.text = text[:max_chars]


def _dxf_add_titleblock(doc, layout, tb, k, ox, oy, values):
    """Import the template as a block, insert it on the sheet and fill in
    the title block attributes."""
    if _DXF_TITLEBLOCK_BLOCK not in doc.blocks:
        block = doc.blocks.new(name=_DXF_TITLEBLOCK_BLOCK, base_point=(tb['x0'], tb['y0']))
        importer = Importer(tb['doc'], doc)
        importer.import_entities(tb['entities'], target_layout=block)
        importer.finalize()
        for e in block:
            e.dxf.layer = 'AQUACELL-TITLEBLOCK'
    ref = layout.add_blockref(
        _DXF_TITLEBLOCK_BLOCK, (ox, oy),
        dxfattribs={'xscale': k, 'yscale': k, 'layer': 'AQUACELL-TITLEBLOCK'},
    )
    ref.add_auto_attribs({tag: str(val) for tag, val in values.items()})
    for attrib in ref.attribs:
        attrib.dxf.layer = 'AQUACELL-TITLEBLOCK'
        tag = attrib.dxf.tag
        if tag == 'LAYOUT':
            # REV_# is left blank (see values dict below), so LAYOUT's usable
            # width runs through that cell to the title block's own right
            # border rather than stopping at the LAYOUT/REV_# divider line.
            cell_w = (tb['x1'] - tb['attdef_x'].get('LAYOUT', tb['x0'])) * k - 0.1
        else:
            cell_w = tb['cells'].get(tag, tb['x1'] - tb['x0']) * k - 0.1
        _dxf_fit_attrib(attrib, cell_w)
    return ref


def _dxf_add_view(layout, box, geo, scale_ft_per_in, caption_lines, frozen_layers=()):
    """Add a locked paper-space viewport filling `box` (paper inches) that
    shows the model-space region `geo` at the given scale, with caption
    lines underneath. `frozen_layers` are hidden in this viewport only, so
    the plan and section views cannot bleed into each other's window."""
    bx0, by0, bx1, by1 = box
    w, h = bx1 - bx0, by1 - by0
    vp = layout.add_viewport(
        center=((bx0 + bx1) / 2.0, (by0 + by1) / 2.0),
        size=(w, h),
        view_center_point=((geo['x0'] + geo['x1']) / 2.0, (geo['y0'] + geo['y1']) / 2.0),
        view_height=h * scale_ft_per_in,
        dxfattribs={'layer': 'AQUACELL-VPORT'},
    )
    vp.dxf.flags = vp.dxf.flags | _DXF_VIEWPORT_LOCK_ZOOM
    if frozen_layers:
        vp.frozen_layers = list(frozen_layers)
    _dxf_add_caption(layout, bx0, by0, caption_lines)
    return vp


def _dxf_add_caption(layout, x, box_bottom, caption_lines):
    y = box_bottom - 0.10 - _DXF_PAPER_CAPTION_IN
    for i, line in enumerate(caption_lines):
        height = _DXF_PAPER_CAPTION_IN if i == 0 else _DXF_PAPER_TEXT_IN
        layout.add_text(line, height=height, dxfattribs={'layer': 'AQUACELL-TEXT'}) \
              .set_placement((x, y))
        y -= height * 1.5


def _dxf_table_width_in(title, lines):
    """Paper-space width (inches) needed for the project data table's widest
    line — used to reserve its sheet column before the plan/section boxes
    are laid out. The title is measured at the caption text height (it's
    drawn larger than the data lines in _dxf_add_table below); measuring it
    at the smaller data-line height here under-reserves the column and lets
    the title overrun the sheet border."""
    title_w = _dxf_text_w(title, _DXF_PAPER_CAPTION_IN)
    lines_w = max((_dxf_text_w(line, _DXF_PAPER_TEXT_IN) for line in lines), default=0)
    return max(title_w, lines_w) + 0.3


def _dxf_add_table(layout, box, title, lines):
    """Draw the project data table directly in paper space — a plain
    stacked text block (no grid lines), matching this sheet's existing
    typographic convention (plan-view notes, section-view captions) rather
    than a bordered spreadsheet grid. Fixed inches, no viewport/scale is
    needed since this is static text, not model-space geometry. Data lines
    use the same text height as viewport captions (_DXF_PAPER_TEXT_IN) so
    this table doesn't read smaller than the rest of the sheet."""
    bx0, _, _, by1 = box
    ts = _DXF_PAPER_TEXT_IN
    y = by1 - _DXF_PAPER_CAPTION_IN
    layout.add_text(title, height=_DXF_PAPER_CAPTION_IN, dxfattribs={'layer': 'AQUACELL-TABLE'}) \
          .set_placement((bx0, y))
    y -= _DXF_PAPER_CAPTION_IN * 1.6
    for line in lines:
        layout.add_text(line, height=ts, dxfattribs={'layer': 'AQUACELL-TABLE'}) \
              .set_placement((bx0, y))
        y -= ts * 1.6


def _clip_row_by_voids(row_rect, voids):
    """Subtract any overlapping void rectangles from one row's own strip,
    splitting it into 0+ sub-rectangles. Both row_rect and each void are
    (x0, y0, x1, y1) in the same tank-local frame, and every boundary is
    grid-snapped to a whole module width/length, so a void's Y-range either
    fully covers a row's Y-strip or misses it entirely — never a partial-
    height cut — which reduces clipping to plain 1-D interval subtraction
    along X. Voids are applied one at a time so two voids landing in the
    same row (rare, but not disallowed) still clip correctly in sequence."""
    x0, y0, x1, y1 = row_rect
    spans = [(x0, x1)]
    for vx0, vy0, vx1, vy1 in voids:
        if vy1 <= y0 or vy0 >= y1:
            continue  # void's Y-range doesn't touch this row's strip
        next_spans = []
        for sx0, sx1 in spans:
            ox0, ox1 = max(sx0, vx0), min(sx1, vx1)
            if ox0 >= ox1:
                next_spans.append((sx0, sx1))  # no overlap on this span
                continue
            if sx0 < ox0:
                next_spans.append((sx0, ox0))  # remainder left of the void
            if ox1 < sx1:
                next_spans.append((ox1, sx1))  # remainder right of the void
        spans = next_spans
    return [(sx0, y0, sx1, y1) for sx0, sx1 in spans if sx1 > sx0]


@app.route('/download_dxf', methods=['POST'])
def download_dxf():

    project_name   = request.form.get('project_name', 'Project')
    project_num    = (request.form.get('project_num', '') or '').strip()
    client         = (request.form.get('client', '') or '').strip()
    estimator      = (request.form.get('estimator', '') or '').strip()
    config         = request.form.get('config', 'SC')
    if config not in ('SC', 'EX'):
        config = 'SC'
    layers         = int(request.form.get('layers', 3) or 3)
    shape_mode     = request.form.get('shape_mode', 'rectangle')
    known_width    = float(request.form.get('known_width', 0) or 0)
    known_length   = float(request.form.get('known_length', 0) or 0)
    liner_on_tank  = request.form.get('liner_on_tank',  '0') == '1'
    liner_on_stone = request.form.get('liner_on_stone', '0') == '1'
    surface_elev_raw     = request.form.get('surface_elev', '').strip()
    tank_bottom_elev_raw = request.form.get('tank_bottom_elev', '').strip()
    # Both fields are optional elsewhere in this app — treat a blank field as
    # "not supplied", not as an explicit 0, so the section view isn't drawn
    # with fabricated EL. 0.00 elevations when the user just hasn't filled
    # these in. An explicitly entered 0 is still honored as a real elevation.
    section_elevations_provided = surface_elev_raw != '' and tank_bottom_elev_raw != ''
    surface_elev     = float(surface_elev_raw)     if surface_elev_raw     != '' else 0.0
    tank_bottom_elev = float(tank_bottom_elev_raw) if tank_bottom_elev_raw != '' else 0.0
    cover_stone      = float(request.form.get('cover_stone', 1.0) or 1.0)
    base_stone       = float(request.form.get('base_stone', 0.333) or 0.333)
    perimeter_stone_width = float(request.form.get('perimeter_stone_width', 1.0) or 1.0)
    stone_void            = float(request.form.get('stone_void', 0.40) or 0.40)
    stone_top_included   = request.form.get('stone_top_included',   '1') == '1'
    stone_perim_included = request.form.get('stone_perim_included', '1') == '1'
    stone_base_included  = request.form.get('stone_base_included',  '1') == '1'

    _dxf_cfg_heights = _DXF_LAYER_HEIGHTS.get(config)
    if _dxf_cfg_heights is None:
        return 'Unknown configuration.', 400
    if layers < 1 or layers > len(_dxf_cfg_heights):
        return f'Layer count for {config} must be between 1 and {len(_dxf_cfg_heights)}.', 400

    # Hard cap on per-layer module count — this route builds one in-memory
    # BLOCKREF entity per module, so unbounded input dimensions (e.g. a
    # stray/malicious 10,000 x 10,000 ft request) could otherwise generate
    # millions of entities and exhaust a web worker. 20,000 modules/layer is
    # far beyond any real AquaCell project footprint.
    _DXF_MAX_MODULES_PER_LAYER = 20000

    if shape_mode == 'complex':
        complex_rows_raw = (request.form.get('complex_rows', '') or '').strip()
        if not complex_rows_raw:
            return ('This complex-shape tank has no row geometry attached — '
                     're-import it from the Site Concept Builder\'s JSON export '
                     'before exporting a DXF.'), 400
        try:
            row_rects_in = json.loads(complex_rows_raw)
        except (TypeError, ValueError):
            return 'Invalid complex-shape row geometry (complex_rows is not valid JSON).', 400
        if not isinstance(row_rects_in, list) or not row_rects_in:
            return 'Invalid complex-shape row geometry (complex_rows must be a non-empty list).', 400
        if len(row_rects_in) > _MAX_SHAPE_ROWS:
            return f'Too many rows in complex-shape geometry (limit {_MAX_SHAPE_ROWS}).', 400

        row_rects = []
        for r in row_rects_in:
            if (not isinstance(r, (list, tuple)) or len(r) != 4
                    or any(isinstance(v, bool) or not isinstance(v, (int, float)) for v in r)):
                return 'Invalid complex-shape row geometry (each row must be [x0, y0, x1, y1]).', 400
            x0, y0, x1, y1 = (float(v) for v in r)
            if x1 <= x0 or y1 <= y0:
                return 'Invalid complex-shape row geometry (a row has non-positive width/length).', 400
            row_rects.append((x0, y0, x1, y1))

        bbox_x0 = min(r[0] for r in row_rects)
        bbox_y0 = min(r[1] for r in row_rects)
        bbox_x1 = max(r[2] for r in row_rects)
        bbox_y1 = max(r[3] for r in row_rects)
        # Shift so the bounding box's own bottom-left corner sits at the
        # drawing origin, matching the (0,0)-anchored convention the
        # rectangular path below (and the dimensioning/table code shared by
        # both paths) already assumes. Y is ALSO flipped (bbox_y1 - y, not
        # y - bbox_y0): row_index increases going DOWN the page in both
        # scbDrawTank()'s canvas (increasing y = increasing canvas-Y = down
        # on screen) and _draw_scb_tank_plan()'s PDF schematic (which
        # explicitly reverses this same y for ReportLab's upward Y axis).
        # DXF model space is also upward-Y like ReportLab, so without the
        # same reversal here a non-symmetric stepped tank would come out
        # top-to-bottom mirrored versus the real site layout.
        shifted_rows = [(x0 - bbox_x0, bbox_y1 - y1, x1 - bbox_x0, bbox_y1 - y0)
                         for (x0, y0, x1, y1) in row_rects]

        for (x0, y0, x1, y1) in shifted_rows:
            if round((x1 - x0) / _DXF_MODULE_WID) <= 0:
                return 'Invalid complex-shape row geometry (a row is narrower than one module).', 400

        crates_wide = crates_long = None  # not meaningful for a stepped footprint
        tank_width  = bbox_x1 - bbox_x0   # bounding box, not a true W x L
        tank_length = bbox_y1 - bbox_y0

        # Site Concept Builder's drawn voids (grid-snapped obstruction
        # rectangles) — optional. Parsed in the SAME tank-local frame as
        # complex_rows, then shifted/flipped the same way so they stay
        # registered to shifted_rows, and clamped to the tank's own bounding
        # box (defensive against any rounding at the edges — a void can't
        # remove area outside the tank it was drawn on).
        complex_voids_raw = (request.form.get('complex_voids', '') or '').strip()
        shifted_voids = []
        if complex_voids_raw:
            try:
                void_rects_in = json.loads(complex_voids_raw)
            except (TypeError, ValueError):
                return 'Invalid complex-shape void geometry (complex_voids is not valid JSON).', 400
            if not isinstance(void_rects_in, list):
                return 'Invalid complex-shape void geometry (complex_voids must be a list).', 400
            if len(void_rects_in) > _MAX_SHAPE_ROWS:
                return f'Too many voids in complex-shape geometry (limit {_MAX_SHAPE_ROWS}).', 400
            for v in void_rects_in:
                if (not isinstance(v, (list, tuple)) or len(v) != 4
                        or any(isinstance(n, bool) or not isinstance(n, (int, float)) for n in v)):
                    return 'Invalid complex-shape void geometry (each void must be [x0, y0, x1, y1]).', 400
                # Rounded to the same 4 decimals as tank_rects_ft itself
                # (calc_site_concept_tank's own 'round(v, 4)') — the void
                # comes from a separate, unrounded JS float computation
                # (scbSnapToGrid), and without matching precision a void
                # meant to land exactly on a row boundary can differ from
                # that boundary by ~1e-15 ft, enough for the row-overlap
                # check below to treat an adjacent row as touched too.
                vx0, vy0, vx1, vy1 = (round(float(n), 4) for n in v)
                if vx1 <= vx0 or vy1 <= vy0:
                    return 'Invalid complex-shape void geometry (a void has non-positive width/length).', 400
                sx0, sy0 = max(vx0 - bbox_x0, 0.0), max(bbox_y1 - vy1, 0.0)
                sx1, sy1 = min(vx1 - bbox_x0, tank_width), min(bbox_y1 - vy0, tank_length)
                if sx1 > sx0 and sy1 > sy0:
                    shifted_voids.append((sx0, sy0, sx1, sy1))

        # complex_voids (Site Concept Builder's export) and the Void Space
        # Entry rows it auto-filled are two independently-editable sources
        # of truth, only ever synced at the moment of that export — nothing
        # re-syncs complex_voids if the user then toggles Void Space Entry
        # off, or edits/deletes/adds a row directly in this calculator.
        # Trust the drawn geometry only when it still agrees with what's
        # actually on the form right now; otherwise it's this stale.
        if not (request.form.get('void_enabled', '0') == '1'):
            shifted_voids = []  # entry disabled — nothing to draw, regardless of stale geometry
        elif shifted_voids:
            _active_void_areas = []
            i = 0
            while f'void_area_{i}' in request.form:
                try:
                    _area = float(request.form.get(f'void_area_{i}', 0) or 0)
                    _dim  = float(request.form.get(f'void_dim_{i}',  0) or 0)
                except ValueError:
                    return 'Invalid Void Space Entry data.', 400
                if _area > 0 and _dim > 0:
                    _active_void_areas.append(_area)
                i += 1
            _drawn_areas = [round((x1 - x0) * (y1 - y0), 2) for (x0, y0, x1, y1) in shifted_voids]
            _row_areas   = _active_void_areas
            _consistent = (len(_drawn_areas) == len(_row_areas)
                            and all(abs(a - b) <= 0.5 for a, b in zip(_drawn_areas, _row_areas)))
            if not _consistent:
                return ('This tank\'s drawn void geometry no longer matches its Void Space Entry '
                         'rows (one was edited, added, or removed after import) — re-import from '
                         'Site Concept Builder, or disable Void Space Entry before exporting.'), 400

        # Each row, clipped around any voids that overlap it — 0, 1, or more
        # pieces per row (a void landing mid-row splits it into two). Every
        # figure below (module count, footprint, storage) is computed from
        # these clipped pieces so plan view, project data table, and BOM all
        # already reflect the hole, instead of being netted out separately.
        drawn_pieces = []
        for row in shifted_rows:
            for piece in _clip_row_by_voids(row, shifted_voids):
                px0, py0, px1, py1 = piece
                cols = round((px1 - px0) / _DXF_MODULE_WID)
                if cols > 0:
                    drawn_pieces.append((piece, cols))

        if shifted_voids and not drawn_pieces:
            return ('This complex-shape tank\'s void geometry removes the entire footprint — '
                     'nothing left to draw. Check the void placement.'), 400

        row_cols = [cols for (_, cols) in drawn_pieces]
        modules_per_layer = sum(row_cols)
        if modules_per_layer > _DXF_MAX_MODULES_PER_LAYER:
            return (f'Footprint is too large for DXF export (over '
                     f'{_DXF_MAX_MODULES_PER_LAYER:,} modules per layer). Contact Wavin '
                     'for large-project CAD support.'), 400

        num_crates = modules_per_layer * layers
        tank_footprint_area = sum((x1 - x0) * (y1 - y0) for (x0, y0, x1, y1), _ in drawn_pieces)
        # Gross (pre-void) footprint — the difference is the void's own
        # physically-excavated-but-unfilled area, netted out of perimeter
        # stone below the same way the main calculate route already nets it:
        # excavation itself stays FULL footprint (voids are dug and
        # re-filled), only the tank/stone storage credit shrinks.
        _gross_footprint_area = sum((x1 - x0) * (y1 - y0) for (x0, y0, x1, y1) in shifted_rows)
        void_area = _gross_footprint_area - tank_footprint_area
    else:
        crates_wide = math.floor(known_width  / _DXF_MODULE_WID)
        crates_long = math.floor(known_length / _DXF_MODULE_LEN)
        if crates_wide <= 0 or crates_long <= 0:
            return 'Enter valid tank dimensions before exporting a DXF.', 400
        modules_per_layer = crates_wide * crates_long
        if modules_per_layer > _DXF_MAX_MODULES_PER_LAYER:
            return (f'Footprint is too large for DXF export (over '
                     f'{_DXF_MAX_MODULES_PER_LAYER:,} modules per layer). Contact Wavin '
                     'for large-project CAD support.'), 400

        tank_width  = crates_wide * _DXF_MODULE_WID
        tank_length = crates_long * _DXF_MODULE_LEN
        num_crates  = modules_per_layer * layers
        tank_footprint_area = tank_width * tank_length
        void_area = 0.0

    layer_heights = _DXF_LAYER_HEIGHTS[config]
    tank_height   = layer_heights[layers - 1] if layers <= len(layer_heights) else layer_heights[-1]
    tank_top_elev        = tank_bottom_elev + tank_height
    top_of_stone_elev    = tank_top_elev + cover_stone
    bottom_of_stone_elev = tank_bottom_elev - base_stone
    cover_depth           = surface_elev - tank_top_elev

    # A void entered through Void Space Entry (area + one dimension, no
    # position) can't be drawn — there's nothing telling this route WHERE in
    # the footprint it sits. complex_voids (Site Concept Builder's drawn,
    # positioned obstruction rectangles, already clipped into drawn_pieces
    # above) is what actually lets a complex-shape export draw a hole;
    # reject only when the tank has an active void with no such position.
    if shape_mode == 'complex' and not shifted_voids:
        _void_check = parse_void_spaces(request.form, perimeter_stone_width, tank_height)
        if _void_check['active']:
            return ('DXF export does not yet support a complex-shape tank with an active '
                     'Void Space Entry that has no drawn position — re-draw the obstruction in '
                     'the Site Concept Builder, or disable Void Space Entry before exporting.'), 400

    # Total storage — mirrors the single-tank rectangular-path formula used
    # by the main calculate route / download_pdf / download_quote (same
    # void ratio, same per-component stone split and inclusion toggles), not
    # re-derived independently. The complex-shape excavation footprint comes
    # from the Site Concept Builder's own complex_excav_area/perim fields
    # (same fields + same auto-estimate fallback already used by the main
    # calculate route and download_stage_csv for this shape mode), not a new
    # rectangle union computed here.
    tank_storage = tank_footprint_area * tank_height * _DXF_VOID_RATIO[config]
    if shape_mode == 'complex':
        excav_area_for_storage = float(request.form.get('complex_excav_area', 0) or 0)
        if excav_area_for_storage <= 0:
            # Same snapped-equivalent-rectangle fallback the main calculate
            # route and download_stage_csv use for this shape mode — NOT the
            # drawn shape's own bounding box, which can be a materially
            # different (larger) rectangle for a stepped footprint and would
            # make this export's TOTAL STORAGE disagree with the calculated
            # system.
            complex_scaled_area = float(request.form.get('complex_scaled_area', 0) or 0)
            complex_known_dim   = float(request.form.get('complex_known_dim', 0) or 0)
            other_dim     = complex_scaled_area / complex_known_dim if complex_known_dim > 0 else 0
            crates_known  = math.floor(complex_known_dim / _DXF_MODULE_WID) if complex_known_dim > 0 else 0
            crates_other  = math.floor(other_dim / _DXF_MODULE_LEN) if other_dim > 0 else 0
            snapped_known = crates_known * _DXF_MODULE_WID
            snapped_other = crates_other * _DXF_MODULE_LEN
            excav_area_for_storage = ((snapped_known + 2 * perimeter_stone_width)
                                       * (snapped_other + 2 * perimeter_stone_width))
    else:
        outer_width  = tank_width  + 2 * perimeter_stone_width
        outer_length = tank_length + 2 * perimeter_stone_width
        excav_area_for_storage = outer_width * outer_length
    stone_top_net   = excav_area_for_storage * cover_stone * stone_void
    stone_perim_net = (excav_area_for_storage - tank_footprint_area - void_area) * tank_height * stone_void
    stone_base_net  = excav_area_for_storage * base_stone * stone_void
    total_storage = (tank_storage
                      + (stone_top_net   if stone_top_included   else 0.0)
                      + (stone_perim_net if stone_perim_included else 0.0)
                      + (stone_base_net  if stone_base_included  else 0.0))

    doc = ezdxf.new('R2010', setup=True)
    doc.header['$INSUNITS'] = 2  # feet
    msp = doc.modelspace()

    for name, color in (
        ('AQUACELL-FOOTPRINT',  5),
        ('AQUACELL-MODULES',    3),
        ('AQUACELL-DIMS',       1),
        ('AQUACELL-TEXT',       7),
        ('AQUACELL-TITLEBLOCK', 7),
        ('AQUACELL-TABLE',      7),
        ('AQUACELL-VOID',       30),
    ):
        if name not in doc.layers:
            doc.layers.add(name=name, color=color)
    # Viewport frames live on a non-plotting layer so they never print.
    if 'AQUACELL-VPORT' not in doc.layers:
        vport_layer = doc.layers.add(name='AQUACELL-VPORT', color=8)
        vport_layer.dxf.plot = 0

    block_name = f'AQUACELL_MODULE_{config}'
    if block_name not in doc.blocks:
        block = doc.blocks.new(name=block_name)
        block.add_lwpolyline(
            [(0, 0), (_DXF_MODULE_WID, 0), (_DXF_MODULE_WID, _DXF_MODULE_LEN), (0, _DXF_MODULE_LEN)],
            format='xy', close=True, dxfattribs={'layer': 'AQUACELL-MODULES'},
        )

    if shape_mode == 'complex':
        # One real per-crate INSERT per module, placed along each drawn
        # piece's own rectangle — not a uniform grid. Each piece (a whole row,
        # or one side of a row a void split in two) is drawn as its own
        # closed footprint outline (no polygon union across pieces), matching
        # how the Site Concept Builder itself represents a stepped tank.
        for (x0, y0, x1, y1), cols in drawn_pieces:
            for col in range(cols):
                msp.add_blockref(
                    block_name, (x0 + col * _DXF_MODULE_WID, y0),
                    dxfattribs={'layer': 'AQUACELL-MODULES'},
                )
            msp.add_lwpolyline(
                [(x0, y0), (x1, y0), (x1, y1), (x0, y1)],
                format='xy', close=True, dxfattribs={'layer': 'AQUACELL-FOOTPRINT'},
            )
        # Void rectangles themselves — drawn as a closed outline plus a
        # diagonal cross (the standard CAD convention for "opening/void"),
        # on their own layer, so the obstruction is visible on the drawing
        # itself and not just named in the plan-view note above.
        for (vx0, vy0, vx1, vy1) in shifted_voids:
            msp.add_lwpolyline(
                [(vx0, vy0), (vx1, vy0), (vx1, vy1), (vx0, vy1)],
                format='xy', close=True, dxfattribs={'layer': 'AQUACELL-VOID'},
            )
            msp.add_line((vx0, vy0), (vx1, vy1), dxfattribs={'layer': 'AQUACELL-VOID'})
            msp.add_line((vx0, vy1), (vx1, vy0), dxfattribs={'layer': 'AQUACELL-VOID'})
    else:
        # Origin at the bottom-left corner of the footprint; columns run along X
        # (module width), rows run along Y (module length) — matches the
        # crates_wide/crates_long convention used everywhere else in this app.
        for row in range(crates_long):
            for col in range(crates_wide):
                msp.add_blockref(
                    block_name, (col * _DXF_MODULE_WID, row * _DXF_MODULE_LEN),
                    dxfattribs={'layer': 'AQUACELL-MODULES'},
                )

        msp.add_lwpolyline(
            [(0, 0), (tank_width, 0), (tank_width, tank_length), (0, tank_length)],
            format='xy', close=True, dxfattribs={'layer': 'AQUACELL-FOOTPRINT'},
        )

    # ══════════════════════════════════════════════════════════════
    #  SHEET SETUP — 24x36 paper-space layout with the Wavin title block.
    #  Done before the annotation is drawn because the plot scale of each
    #  view decides how big its model-space text and dimensions must be.
    # ══════════════════════════════════════════════════════════════

    sheet = doc.layouts.new(_DXF_SHEET_LAYOUT_NAME)
    if 'Layout1' in doc.layout_names():
        doc.layouts.delete('Layout1')
    margins_in = tuple(m / 25.4 for m in _DXF_SHEET_MARGINS_MM)
    sheet.page_setup(
        size=_DXF_SHEET_PAPER_IN, margins=margins_in, units='inch',
        rotation=_DXF_SHEET_ROTATION, scale=(1, 1), name='ARCH_D',
        device=_DXF_SHEET_DEVICE,
    )
    plot = sheet.dxf_layout.dxf
    plot.plot_layout_flags   = _DXF_SHEET_PLOT_FLAGS
    plot.current_style_sheet = _DXF_SHEET_STYLE_SHEET
    plot.plot_type           = _DXF_SHEET_PLOT_TYPE
    # Printable area as it appears after the 90° rotation: X runs along the
    # 36" edge (which carries the top/bottom margins of the unrotated paper),
    # Y along the 24" edge. Paper-space origin is the printable area's
    # lower-left corner.
    top_m, right_m, bottom_m, left_m = margins_in
    printable_w = _DXF_SHEET_PAPER_IN[1] - top_m - bottom_m
    printable_h = _DXF_SHEET_PAPER_IN[0] - left_m - right_m
    plot.limmin = (-bottom_m, -left_m)
    plot.limmax = (printable_w + top_m, printable_h + right_m)

    titleblock = _dxf_titleblock_template()
    tb_k, tb_ox, tb_oy, (cx0, cy0, cx1, cy1) = _dxf_titleblock_placement(titleblock, printable_w, printable_h)

    # Project data table — Model Type, elevations A-E (when entered), W x L,
    # footprint, and total storage. Built here (before the view boxes are
    # laid out) so its reserved sheet column can be sized to its own text.
    table_title = 'PROJECT DATA TABLE'
    table_lines = [f'MODEL TYPE: {config}-{layers}   ({tank_height:.2f} FT)']
    if section_elevations_provided:
        table_lines += [
            f'A  SURFACE ELEV:      {surface_elev:.2f}',
            f'B  TOP OF STONE:      {top_of_stone_elev:.2f}',
            f'C  TOP OF TANK:       {tank_top_elev:.2f}',
            f'D  BOTTOM OF TANK:    {tank_bottom_elev:.2f}',
            f'E  BOT. BASE STONE:   {bottom_of_stone_elev:.2f}',
        ]
    else:
        table_lines.append('ELEVATIONS (A-E) NOT ENTERED')
    dims_line = (f'BOUNDING BOX:   {tank_width:.2f} x {tank_length:.2f} FT' if shape_mode == 'complex'
                 else f'W x L:          {tank_width:.2f} x {tank_length:.2f} FT')
    table_lines += [
        dims_line,
        f'FOOTPRINT:      {tank_footprint_area:,.2f} SQ FT',
        f'TOTAL STORAGE:  {total_storage:,.2f} CU FT',
    ]
    table_col_w = _dxf_table_width_in(table_title, table_lines)

    pad  = _DXF_VIEW_PAD_IN
    view_y0 = cy0 + _DXF_CAPTION_BAND_IN
    view_y1 = cy1 - pad
    # table_box's own right edge sits `pad` inside the true border (cx1), same
    # inset every other box uses; its width is exactly table_col_w, which
    # already has its own safety margin baked in (see _dxf_table_width_in) —
    # so table_left is the single new "effective right border" the
    # plan/section carve-out below uses in place of cx1, with its own `pad`
    # gap preserved between the table and whatever sits to its left.
    table_left = cx1 - pad - table_col_w
    table_box  = (table_left, view_y0, cx1 - pad, view_y1)
    if section_elevations_provided:
        plan_box    = (cx0 + pad, view_y0, table_left - _DXF_SECTION_COLUMN_IN - pad, view_y1)
        section_box = (table_left - _DXF_SECTION_COLUMN_IN + pad, view_y0, table_left - pad, view_y1)
    else:
        plan_box    = (cx0 + pad, view_y0, table_left - pad, view_y1)
        section_box = None

    # ══════════════════════════════════════════════════════════════
    #  PLAN VIEW — dimensions + project notes, sized for the plan scale
    # ══════════════════════════════════════════════════════════════

    generated_str = datetime.datetime.now().strftime('%m/%d/%Y')
    config_label  = 'SC - Standard Capacity' if config == 'SC' else 'EX - Extra Strong'
    if shape_mode == 'complex':
        modules_per_layer_detail = f'{modules_per_layer:,} (stepped footprint, {len(shifted_rows)} rows)'
        footprint_detail = (f'{tank_footprint_area:,.2f} sq ft '
                             f'(bounding box {tank_width:.2f} ft x {tank_length:.2f} ft)')
    else:
        modules_per_layer_detail = f'{modules_per_layer:,} ({crates_wide} wide x {crates_long} long)'
        footprint_detail = f'{tank_width:.2f} ft x {tank_length:.2f} ft'
    text_lines = [
        f'PROJECT: {(project_name or "Project").strip()}',
        f'CONFIGURATION: {config_label}',
        f'MODULES PER LAYER (AS DRAWN): {modules_per_layer_detail}',
        f'TOTAL MODULES, ALL LAYERS: {num_crates:,} ({layers}-LAYER {config} - stacking not shown in plan view)',
        f'FOOTPRINT: {footprint_detail}',
        f'GENERATED: {generated_str}',
    ]
    if liner_on_tank or liner_on_stone:
        if liner_on_tank and liner_on_stone:
            scope = 'tank + stone envelope'
        elif liner_on_tank:
            scope = 'tank envelope'
        else:
            scope = 'stone envelope'
        text_lines.append(f'LINER: Selected ({scope}) - geometry not shown, callout only')
    if shape_mode == 'complex' and shifted_voids:
        text_lines.append(f'VOID(S): {len(shifted_voids)} obstruction(s) shown, '
                           f'{void_area:,.2f} sq ft excluded from footprint')
    if not section_elevations_provided:
        text_lines.insert(0, 'CROSS-SECTION VIEW OMITTED - Estimated Surface Elevation and/or '
                             'AquaCell Tank Bottom Elevation were not entered.')
    disc_lines = textwrap.wrap(_DXF_DISCLAIMER, width=110)

    def plan_geometry(s):
        th = _DXF_PAPER_TEXT_IN * s
        ts = _DXF_PAPER_TEXT_SMALL_IN * s
        dim_off = 0.5 * s
        line_h  = th * 1.4
        text_y  = tank_length + dim_off + 0.25 * s     # baseline of the lowest note line
        disc_y  = -dim_off - 0.35 * s                  # baseline of the first disclaimer line
        return {
            's': s, 'th': th, 'ts': ts, 'dim_off': dim_off, 'line_h': line_h,
            'text_y': text_y, 'disc_y': disc_y,
            'x0': -(dim_off + 0.35 * s),
            'y0': disc_y - len(disc_lines) * ts * 1.4,
            'x1': max(tank_width + 0.35 * s,
                      _dxf_text_w(max(text_lines, key=len), th),
                      _dxf_text_w(max(disc_lines, key=len), ts)),
            'y1': text_y + len(text_lines) * line_h + 0.1 * s,
        }

    plan_scale, plan, plan_scale_std = _dxf_pick_scale(
        plan_geometry,
        (plan_box[2] - plan_box[0]) - _DXF_VIEW_FIT_SLACK_IN,
        (plan_box[3] - plan_box[1]) - _DXF_VIEW_FIT_SLACK_IN,
    )

    _dxf_dimstyle(doc, 'AQUACELL_FT', plan_scale)

    dim_w = msp.add_linear_dim(
        base=(0, -plan['dim_off']), p1=(0, 0), p2=(tank_width, 0),
        dimstyle='AQUACELL_FT', dxfattribs={'layer': 'AQUACELL-DIMS'},
    )
    dim_w.render()

    dim_l = msp.add_linear_dim(
        base=(-plan['dim_off'], 0), p1=(0, 0), p2=(0, tank_length), angle=90,
        dimstyle='AQUACELL_FT', dxfattribs={'layer': 'AQUACELL-DIMS'},
    )
    dim_l.render()

    for i, line in enumerate(text_lines):
        msp.add_text(line, height=plan['th'], dxfattribs={'layer': 'AQUACELL-TEXT'}) \
           .set_placement((0, plan['text_y'] + (len(text_lines) - 1 - i) * plan['line_h']))

    for i, line in enumerate(disc_lines):
        msp.add_text(line, height=plan['ts'], dxfattribs={'layer': 'AQUACELL-TEXT'}) \
           .set_placement((0, plan['disc_y'] - i * plan['ts'] * 1.4))

    # ══════════════════════════════════════════════════════════════
    #  CROSS-SECTION VIEW — elevation-based, offset to the right of the
    #  plan view. Only drawn if both elevation inputs were actually
    #  supplied (not just defaulted from a blank field) — otherwise this
    #  would fabricate a section with invented EL. 0.00 elevations. Real
    #  project elevations are used directly as Y coordinates (not a local
    #  0-based frame), so a CAD user can read elevations straight off the
    #  drawing. Horizontal width is a fixed representative width on paper,
    #  not tied to tank_width — this view is "to scale" vertically only,
    #  matching the existing schematic conventions elsewhere in this app
    #  (see the "CROSS-SECTION (NOT TO SCALE)" diagrams and index.html's
    #  own client-side drawSection()).
    # ══════════════════════════════════════════════════════════════

    section_scale = None
    if section_elevations_provided:
        for name, color in (
            ('AQUACELL-SECTION-SURFACE', 4),
            ('AQUACELL-SECTION-STONE',   8),
            ('AQUACELL-SECTION-TANK',    3),
            ('AQUACELL-SECTION-DIMS',    1),
            ('AQUACELL-SECTION-TEXT',    7),
        ):
            if name not in doc.layers:
                doc.layers.add(name=name, color=color)

        coincidence_tol = 0.005  # ft — treat elevations this close as the same line
        top_coincides    = abs(top_of_stone_elev - tank_top_elev) < coincidence_tol
        bottom_coincides = abs(bottom_of_stone_elev - tank_bottom_elev) < coincidence_tol

        top_label = (f'TOP OF TANK / TOP OF STONE  EL. {tank_top_elev:.2f}' if top_coincides
                     else f'TOP OF TANK  EL. {tank_top_elev:.2f}')
        bottom_label = (f'BOTTOM OF TANK / BOTTOM OF STONE  EL. {tank_bottom_elev:.2f}' if bottom_coincides
                        else f'BOTTOM OF TANK  EL. {tank_bottom_elev:.2f}')
        surface_label = f'PROPOSED SURFACE  EL. {surface_elev:.2f}'
        # Actual cover-depth callout (Surface − Top of Tank) — a real DXF
        # linear dimension (which always displays the positive geometric
        # distance between its two points) plus an explicit text value. When
        # the elevations are inverted (surface at or below top of tank — an
        # invalid configuration), the signed subtraction would show a
        # negative number that contradicts the dimension's positive reading;
        # show a clear warning instead so the two never disagree.
        if cover_depth >= 0:
            cover_text = f'ACTUAL COVER DEPTH: {cover_depth:.2f} FT'
        else:
            cover_text = (f'WARNING: TOP OF TANK IS {abs(cover_depth):.2f} FT ABOVE PROPOSED '
                          'SURFACE - INVALID ELEVATIONS, VERIFY INPUTS')
        # Wrapped so the warning form still fits the section's sheet column.
        cover_lines = textwrap.wrap(cover_text, width=44)
        # Two lines, not one long string: at the section column's fixed paper
        # width, annotation text is sized in paper inches regardless of plot
        # scale (see _dxf_pick_scale), so a single ~85-character line can run
        # off the sheet edge at every scale — no scale choice makes it any
        # narrower on paper. Splitting it the way the plan view's own caption
        # lines already are is what actually shortens it.
        section_title_line1 = 'CROSS-SECTION - VERTICAL TO SCALE, HORIZONTAL NOT TO SCALE'
        section_title_line2 = f'GENERATED: {generated_str}'
        section_disc_lines = textwrap.wrap(_DXF_DISCLAIMER, width=60)

        # Model-space placement: to the right of everything the PLAN viewport
        # can see (its paper width times its scale, centred on the plan
        # extents), not merely past the plan's drawn extents, so the section
        # never appears inside the plan view. The viewports additionally
        # freeze each other's layers (see the sheet composition below).
        plan_visible_right = ((plan['x0'] + plan['x1']) / 2.0
                              + (plan_box[2] - plan_box[0]) * plan_scale / 2.0)

        def section_geometry(s):
            th = _DXF_PAPER_TEXT_IN * s
            ts = _DXF_PAPER_TEXT_SMALL_IN * s
            sec_w    = _DXF_SECTION_WIDTH_IN * s
            overhang = sec_w * 0.25
            # Everything drawn left of the stack: surface overhang, the
            # cover-depth dimension line and its rotated text.
            left_reach = overhang + 0.3 * s + 0.6 * s
            sec_x0   = plan_visible_right + 0.5 * s + left_reach
            sec_x1   = sec_x0 + sec_w
            dim_base_x = sec_x0 - overhang - 0.3 * s
            label_x  = sec_x1 + 0.1 * s
            items = [
                (tank_top_elev,    top_label,     'AQUACELL-SECTION-TANK'),
                (tank_bottom_elev, bottom_label,  'AQUACELL-SECTION-TANK'),
                (surface_elev,     surface_label, 'AQUACELL-SECTION-SURFACE'),
            ]
            for k in range(layers - 1):
                boundary_elev = tank_bottom_elev + layer_heights[k]
                items.append((boundary_elev, f'EL. {boundary_elev:.2f}', 'AQUACELL-SECTION-TANK'))
            if not top_coincides:
                items.append((top_of_stone_elev, f'TOP OF STONE  EL. {top_of_stone_elev:.2f}',
                              'AQUACELL-SECTION-STONE'))
            if not bottom_coincides:
                items.append((bottom_of_stone_elev, f'BOTTOM OF STONE  EL. {bottom_of_stone_elev:.2f}',
                              'AQUACELL-SECTION-STONE'))
            # Cover-depth value directly under the surface label, on the label side.
            for i, line in enumerate(cover_lines):
                items.append((surface_elev - th * (1.6 + 1.3 * i), line, 'AQUACELL-SECTION-DIMS'))
            labels = _dxf_stack_labels(items, th)
            lowest_label_y = min(y for y, _, _ in labels)
            # Title sits above the highest line; the disclaimer below the
            # lowest of the stone, the surface (which may be far below the
            # tank when elevations are inverted) and the last stacked label.
            title_y = max(surface_elev, top_of_stone_elev) + 0.3 * s
            disc_y  = min(bottom_of_stone_elev, surface_elev, lowest_label_y) - 0.4 * s
            # Title lines start at sec_x0 (not label_x), so their reach is
            # measured from there directly rather than folded into the
            # label-relative `widest` term below.
            title_right = sec_x0 + max(_dxf_text_w(section_title_line1, ts),
                                       _dxf_text_w(section_title_line2, ts))
            widest  = max(max(_dxf_text_w(text, th) for _, text, _ in labels),
                          _dxf_text_w(max(section_disc_lines, key=len), ts))
            return {
                's': s, 'th': th, 'ts': ts, 'sec_x0': sec_x0, 'sec_x1': sec_x1,
                'overhang': overhang, 'dim_base_x': dim_base_x, 'label_x': label_x,
                'title_y': title_y, 'disc_y': disc_y, 'labels': labels,
                'x0': sec_x0 - left_reach,
                'y0': disc_y - len(section_disc_lines) * ts * 1.4,
                'x1': max(label_x + widest, title_right),
                'y1': title_y + ts * 1.2,
            }

        section_scale, sec, section_scale_std = _dxf_pick_scale(
            section_geometry,
            (section_box[2] - section_box[0]) - _DXF_VIEW_FIT_SLACK_IN,
            (section_box[3] - section_box[1]) - _DXF_VIEW_FIT_SLACK_IN,
        )
        _dxf_dimstyle(doc, 'AQUACELL_FT_SECTION', section_scale)

        sec_x0, sec_x1, label_x = sec['sec_x0'], sec['sec_x1'], sec['label_x']
        th, ts = sec['th'], sec['ts']

        # Tank envelope (bottom to top) + interior stack boundaries. The
        # envelope's own top/bottom edges already mark tank_bottom_elev and
        # tank_top_elev, so only the *interior* boundaries (between stacked
        # layers) get a separate line — avoids drawing a duplicate coincident
        # line on top of the envelope edge.
        msp.add_lwpolyline(
            [(sec_x0, tank_bottom_elev), (sec_x1, tank_bottom_elev),
             (sec_x1, tank_top_elev), (sec_x0, tank_top_elev)],
            format='xy', close=True, dxfattribs={'layer': 'AQUACELL-SECTION-TANK'},
        )
        for k in range(layers - 1):
            boundary_elev = tank_bottom_elev + layer_heights[k]
            msp.add_line((sec_x0, boundary_elev), (sec_x1, boundary_elev),
                          dxfattribs={'layer': 'AQUACELL-SECTION-TANK'})

        # Stone lines are always drawn (cover_stone/base_stone are plain
        # thickness inputs with sensible defaults, not gated behind an
        # inclusion toggle; the stone_*_included flags elsewhere in this app
        # only affect whether stone volume counts toward storage totals, not
        # whether it physically exists in the section). When a thickness is
        # exactly zero, the stone line coincides with the tank envelope edge
        # — the labels were merged above instead of stacking two at one point.
        msp.add_line((sec_x0, top_of_stone_elev), (sec_x1, top_of_stone_elev),
                      dxfattribs={'layer': 'AQUACELL-SECTION-STONE'})
        msp.add_line((sec_x0, bottom_of_stone_elev), (sec_x1, bottom_of_stone_elev),
                      dxfattribs={'layer': 'AQUACELL-SECTION-STONE'})

        # Proposed surface line — drawn wider than the stack so it reads as a
        # ground line, not just another stack boundary.
        msp.add_line((sec_x0 - sec['overhang'], surface_elev), (sec_x1 + sec['overhang'], surface_elev),
                      dxfattribs={'layer': 'AQUACELL-SECTION-SURFACE'})

        cover_dim = msp.add_linear_dim(
            base=(sec['dim_base_x'], (surface_elev + tank_top_elev) / 2),
            p1=(sec_x0, surface_elev), p2=(sec_x0, tank_top_elev), angle=90,
            dimstyle='AQUACELL_FT_SECTION', dxfattribs={'layer': 'AQUACELL-SECTION-DIMS'},
        )
        cover_dim.render()

        # Right-hand labels, already stacked by section_geometry().
        for y, text, layer in sec['labels']:
            msp.add_text(text, height=th, dxfattribs={'layer': layer}) \
               .set_placement((label_x, y))

        # Section-view text block — title/generation date + disclaimer,
        # duplicated here (not just on the plan view) so the section reads
        # standalone if a viewer zooms/pans to it without the plan view in
        # frame. Two lines (see section_title_line1/2 above) so neither runs
        # off the section column's fixed paper width.
        msp.add_text(section_title_line1, height=ts, dxfattribs={'layer': 'AQUACELL-SECTION-TEXT'}) \
           .set_placement((sec_x0, sec['title_y']))
        msp.add_text(section_title_line2, height=ts, dxfattribs={'layer': 'AQUACELL-SECTION-TEXT'}) \
           .set_placement((sec_x0, sec['title_y'] - ts * 1.4))
        for i, line in enumerate(section_disc_lines):
            msp.add_text(line, height=ts, dxfattribs={'layer': 'AQUACELL-SECTION-TEXT'}) \
               .set_placement((sec_x0, sec['disc_y'] - i * ts * 1.4))

    # ══════════════════════════════════════════════════════════════
    #  SHEET COMPOSITION — viewports, captions, title block attributes
    # ══════════════════════════════════════════════════════════════

    # Each viewport freezes the other view's layers so neither can bleed
    # into the other's window whatever region the viewport aspect exposes.
    plan_layers    = ['AQUACELL-FOOTPRINT', 'AQUACELL-MODULES', 'AQUACELL-DIMS', 'AQUACELL-TEXT', 'AQUACELL-VOID']
    section_layers = [layer.dxf.name for layer in doc.layers
                      if layer.dxf.name.startswith('AQUACELL-SECTION-')]
    if shape_mode == 'complex':
        plan_caption_line2 = (f'{config}-{layers} AQUACELL - {modules_per_layer:,} MODULES PER LAYER - '
                               f'FOOTPRINT {tank_footprint_area:,.2f} SQ FT (STEPPED SHAPE)')
    else:
        plan_caption_line2 = (f'{config}-{layers} AQUACELL - {crates_wide} x {crates_long} MODULES PER LAYER - '
                               f'FOOTPRINT {tank_width:.2f} FT x {tank_length:.2f} FT')
    _dxf_add_view(sheet, plan_box, plan, plan_scale, [
        f'PLAN VIEW    SCALE: {_dxf_scale_label(plan_scale, plan_scale_std)}',
        plan_caption_line2,
    ], frozen_layers=section_layers)
    if section_elevations_provided:
        _dxf_add_view(sheet, section_box, sec, section_scale, [
            f'CROSS-SECTION    SCALE: {_dxf_scale_label(section_scale, section_scale_std)} (VERTICAL)',
            'HORIZONTAL WIDTH NOT TO SCALE - ELEVATIONS AS ENTERED',
        ], frozen_layers=plan_layers)
    else:
        _dxf_add_caption(sheet, table_left - _DXF_SECTION_COLUMN_IN + pad, view_y0, [
            'CROSS-SECTION OMITTED',
            'Surface and/or tank bottom elevation not entered.',
        ])

    _dxf_add_table(sheet, table_box, table_title, table_lines)

    # Title block SCALE: the one standard scale when every view shares it,
    # otherwise "AS NOTED" and the captions carry each view's scale.
    if plan_scale_std and (section_scale is None or (section_scale == plan_scale and section_scale_std)):
        scale_text = _dxf_scale_label(plan_scale)
    else:
        scale_text = 'AS NOTED'
    _dxf_add_titleblock(doc, sheet, titleblock, tb_k, tb_ox, tb_oy, {
        'PROJECT_NAME': (project_name or 'Project').strip(),
        'PROJECT_NUM':  project_num,
        'DATE':         generated_str,
        'SCALE':        scale_text,
        'CLIENT':       client,
        'LAYOUT':       f'{config}-{layers} TANK PLAN' + (' & SECTION' if section_elevations_provided else ''),
        # Left blank per James's review: a computed export has no revision
        # history to report, and blanking this cell frees its width for
        # LAYOUT (see the LAYOUT special-case in _dxf_add_titleblock above).
        'REV_#':        '',
        'ESTIMATOR':    estimator,
    })

    # Open on the sheet, not on Model, so Plot picks up the page setup
    # straight away ($TILEMODE 0 = a paper-space layout is current).
    doc.layouts.set_active_layout(_DXF_SHEET_LAYOUT_NAME)
    doc.header['$TILEMODE'] = 0

    stream = io.StringIO()
    doc.write(stream)
    buffer = BytesIO(stream.getvalue().encode('utf-8'))
    buffer.seek(0)

    safe_name = (project_name or 'Project').strip().replace(' ', '_')
    return send_file(
        buffer, as_attachment=True,
        download_name=f'AquaCell_Layout_{safe_name}_{datetime.datetime.now().strftime("%m%d%Y")}.dxf',
        mimetype='application/dxf',
    )


# ══════════════════════════════════════════════════════════════════
#  DOWNLOAD STAGE STORAGE CSV
# ══════════════════════════════════════════════════════════════════

@app.route('/download_cad_table_xlsx', methods=['POST'])
def download_cad_table_xlsx():
    """CAD Table export as .xlsx. The browser builds the rows (they depend on
    on-screen toggles: stone inclusion, liner, geogrid) and posts them here as
    JSON [[label, col_b, col_c], ...]; numbers are written as real numbers with
    a 0.00 format so AutoCAD Data Link shows 1.00, not 1. A cell sent as
    {"int": n} is a whole-number count (BOM quantities) written with a 0
    format. Title rows (text in A only) are merged A:C; rows with column B
    blank are merged A:B. Filename is set client-side via a.download."""
    from openpyxl import Workbook
    from openpyxl.styles import Font, Alignment

    data = request.get_json(silent=True) or {}
    rows = data.get('rows')
    if not isinstance(rows, list) or not rows or len(rows) > 200:
        return jsonify({'error': 'No table rows provided'}), 400

    wb = Workbook()
    ws = wb.active
    ws.title = 'CAD Table'
    bold = Font(bold=True)
    # Row 1 (Total System Storage) is the at-a-glance figure: slightly larger + bold.
    headline = Font(bold=True, size=14)
    for r_idx, row in enumerate(rows, start=1):
        if not isinstance(row, list) or len(row) != 3:
            return jsonify({'error': f'Row {r_idx} must have 3 cells'}), 400
        is_title = row[1] in ('', None) and row[2] in ('', None)
        for c_idx, val in enumerate(row, start=1):
            is_count = False
            if isinstance(val, dict):
                n = val.get('int')
                if set(val) != {'int'} or isinstance(n, bool) or not isinstance(n, (int, float)):
                    return jsonify({'error': f'Row {r_idx} has an invalid cell'}), 400
                val, is_count = int(round(n)), True
            if isinstance(val, bool) or not isinstance(val, (str, int, float, type(None))):
                return jsonify({'error': f'Row {r_idx} has an invalid cell'}), 400
            cell = ws.cell(row=r_idx, column=c_idx, value=None if val == '' else val)
            if isinstance(val, (int, float)):
                cell.number_format = '0' if is_count else '0.00'
                cell.alignment = Alignment(horizontal='right')
            elif c_idx > 1:
                cell.alignment = Alignment(horizontal='center')
            if is_title:
                cell.font = bold
            if r_idx == 1:
                cell.font = headline
        # Merged cells: a title row (text in A only) spans A:C, centered; a
        # row with column B blank merges A:B so the label spans both.
        if is_title:
            ws.merge_cells(start_row=r_idx, start_column=1, end_row=r_idx, end_column=3)
            ws.cell(row=r_idx, column=1).alignment = Alignment(horizontal='center')
        elif row[1] in ('', None):
            ws.merge_cells(start_row=r_idx, start_column=1, end_row=r_idx, end_column=2)
    ws.column_dimensions['A'].width = 40
    ws.column_dimensions['B'].width = 14
    ws.column_dimensions['C'].width = 14

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return send_file(buf, as_attachment=True, download_name='AquaCell_CAD_Table.xlsx',
                     mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')


@app.route('/download_stage_csv', methods=['POST'])
def download_stage_csv():
    import csv
    import io as _io

    project_name       = request.form.get('project_name', 'Project')
    config             = request.form.get('config', 'SC')
    layers             = int(request.form.get('layers', 3))
    surface_elev       = float(request.form.get('surface_elev', 0) or 0)
    tank_bottom_elev   = float(request.form.get('tank_bottom_elev', 0) or 0)
    known_width        = float(request.form.get('known_width', 0) or 0)
    known_length       = float(request.form.get('known_length', 0) or 0)
    perimeter_stone_width = float(request.form.get('perimeter_stone_width', 1.0) or 1.0)
    cover_stone        = float(request.form.get('cover_stone', 1.0) or 1.0)
    base_stone         = float(request.form.get('base_stone', 0.333) or 0.333)
    stone_void         = float(request.form.get('stone_void', 0.40) or 0.40)
    stage_increment_in = int(request.form.get('stage_increment_in', 12) or 12)
    shape_mode         = request.form.get('shape_mode', 'rectangle')

    MODULE_WID = 1.9685
    MODULE_LEN = 3.937

    if config == 'SC':
        layer_heights = SC_LAYER_HEIGHTS
        void_ratio    = 0.95486
    else:
        layer_heights = EX_LAYER_HEIGHTS
        void_ratio    = 0.92633

    tank_height        = layer_heights[layers-1] if layers <= len(layer_heights) else layer_heights[-1]
    total_system_depth = base_stone + tank_height + cover_stone

    if shape_mode == 'complex':
        complex_scaled_area = float(request.form.get('complex_scaled_area', 0) or 0)
        complex_known_dim   = float(request.form.get('complex_known_dim', 0) or 0)
        complex_excav_area  = float(request.form.get('complex_excav_area', 0) or 0)
        other_dim     = complex_scaled_area / complex_known_dim if complex_known_dim > 0 else 0
        crates_known  = math.floor(complex_known_dim / MODULE_WID) if complex_known_dim > 0 else 0
        crates_other  = math.floor(other_dim / MODULE_LEN) if other_dim > 0 else 0
        snapped_known = crates_known * MODULE_WID
        snapped_other = crates_other * MODULE_LEN
        # ── Void Space Entry — net the tank, exclude core from storage ──
        vs = parse_void_spaces(request.form, perimeter_stone_width, tank_height)
        _net_tank_area = max(0.0, snapped_known * snapped_other - vs['total_area'])
        gross_vol     = _net_tank_area * tank_height
        tank_storage  = gross_vol * void_ratio
        if complex_excav_area <= 0:
            complex_excav_area = (snapped_known + 2*perimeter_stone_width) * (snapped_other + 2*perimeter_stone_width)
        void_fill_vol = vs['fill_vol'] if vs['active'] else 0.0
        stone_envelope_volume = max(0.0, complex_excav_area * total_system_depth - gross_vol - void_fill_vol)
    else:
        crates_wide   = math.floor(known_width / MODULE_WID)
        crates_long   = math.floor(known_length / MODULE_LEN)
        tank_width    = crates_wide * MODULE_WID
        tank_length   = crates_long * MODULE_LEN
        gross_vol     = tank_width * tank_length * tank_height
        tank_storage  = gross_vol * void_ratio
        outer_width   = tank_width + 2*perimeter_stone_width
        outer_length  = tank_length + 2*perimeter_stone_width
        stone_envelope_volume = outer_width * outer_length * total_system_depth - gross_vol
        vs            = dict(_VOID_INERT)
        void_fill_vol = 0.0

    total_stone_storage = stone_envelope_volume * stone_void

    # ── Stone layer inclusion toggles ─────────────────────────────
    stone_top_included   = request.form.get('stone_top_included',   '1') == '1'
    stone_perim_included = request.form.get('stone_perim_included', '1') == '1'
    stone_base_included  = request.form.get('stone_base_included',  '1') == '1'

    # Compute full net volumes by layer so we can apply the toggle ratio
    if shape_mode == 'complex':
        _excav_area = complex_excav_area
        _tank_fp    = _net_tank_area
        _void_area  = vs['total_area'] if vs['active'] else 0.0
    else:
        _excav_area = outer_width * outer_length
        _tank_fp    = tank_width * tank_length
        _void_area  = 0.0

    _top_net   = round(_excav_area * cover_stone * stone_void, 4)
    _perim_net = round((_excav_area - _tank_fp - _void_area) * tank_height * stone_void, 4)
    _base_net  = round(_excav_area * base_stone * stone_void, 4)
    _full_net  = _top_net + _perim_net + _base_net

    _incl_net  = ((  _top_net if stone_top_included   else 0)
               + (_perim_net if stone_perim_included else 0)
               + ( _base_net if stone_base_included  else 0))

    stone_ratio = _incl_net / _full_net if _full_net > 0 else 0.0
    total_stone_storage_csv = total_stone_storage * stone_ratio

    # Build the toggle label for the CSV header
    incl_labels = []
    if stone_top_included:   incl_labels.append('Top')
    if stone_perim_included: incl_labels.append('Perimeter')
    if stone_base_included:  incl_labels.append('Base')
    incl_str = ', '.join(incl_labels) if incl_labels else 'None'

    # Build rows
    increment_ft  = stage_increment_in / 12.0
    top_of_stone  = tank_bottom_elev + tank_height + cover_stone
    current_elev  = tank_bottom_elev - base_stone
    rows = []
    while current_elev <= top_of_stone + 0.01:
        depth_tank  = max(0, min(tank_height, current_elev - tank_bottom_elev))
        tank_vol    = (depth_tank / tank_height) * tank_storage if tank_height > 0 else 0
        depth_stone = max(0, min(total_system_depth, current_elev - (tank_bottom_elev - base_stone)))
        stone_vol   = (depth_stone / total_system_depth) * total_stone_storage_csv if total_system_depth > 0 else 0
        rows.append((round(current_elev, 4), round(tank_vol, 2), round(stone_vol, 2), round(tank_vol + stone_vol, 2)))
        current_elev += increment_ft

    # Write CSV with metadata header
    output = _io.StringIO()
    writer = csv.writer(output)
    writer.writerow(['# AquaCell Stage-Storage Table'])
    writer.writerow([f'# Project: {project_name}'])
    writer.writerow([f'# Configuration: {config}-{layers}  |  Stage Increment: {stage_increment_in} in'])
    writer.writerow([f'# Tank Bottom Elev: {tank_bottom_elev} ft  |  Surface Elev: {surface_elev} ft'])
    writer.writerow([f'# Stone Layers Included in Net Total: {incl_str}'])
    if vs['active']:
        writer.writerow([f"# Void Spaces: {len(vs['voids'])}  |  -{round(vs['total_area'],1)} ft2 tank area  |  Void Fill by others - NO storage credit"])
    writer.writerow([f'# Generated: {datetime.datetime.now().strftime("%m/%d/%Y %H:%M")}'])
    writer.writerow([])
    writer.writerow(['Elevation (ft)', 'Tank Storage (ft3)', 'Stone Storage (ft3)', 'Total Storage (ft3)'])
    for row in rows:
        writer.writerow(row)

    output.seek(0)
    safe_name = (project_name or 'Project').strip().replace(' ', '_')
    return send_file(
        _io.BytesIO(output.getvalue().encode('utf-8')),
        as_attachment=True,
        download_name=f'AquaCell_StageStorage_{safe_name}_{datetime.datetime.now().strftime("%m%d%Y")}.csv',
        mimetype='text/csv'
    )


# ══════════════════════════════════════════════════════════════════
#  DOWNLOAD QUOTE  — Materials Quote PDF
# ══════════════════════════════════════════════════════════════════

@app.route('/download_quote', methods=['POST'])
def download_quote():
  if not PRICING_ENABLED:
      abort(404)
  try:

      # ── Collect form fields ──────────────────────────────────────
      project_name     = request.form.get('project_name', '')
      project_num      = request.form.get('project_num', '')
      location         = request.form.get('location', '')
      site_address     = request.form.get('site_address', '')
      client           = request.form.get('client', '')
      estimator        = request.form.get('estimator', '')
      estimator_email  = request.form.get('estimator_email', '')
      config           = request.form.get('config', 'SC')
      layers           = int(request.form.get('layers', 3))
      traffic_load     = request.form.get('traffic_load', 'HS20')
      known_width      = float(request.form.get('known_width', 0) or 0)
      known_length     = float(request.form.get('known_length', 0) or 0)
      perimeter_stone_width = float(request.form.get('perimeter_stone_width', 1.0) or 1.0)
      cover_stone      = float(request.form.get('cover_stone', 1.0) or 1.0)
      base_stone       = float(request.form.get('base_stone', 0.333) or 0.333)
      stone_void       = float(request.form.get('stone_void', 0.40) or 0.40)
      geoWaste         = int(request.form.get('geoWaste', 10) or 10)
      min_storage      = float(request.form.get('min_storage', 0) or 0)
      pipe_connectors  = int(request.form.get('pipe_connectors', 0) or 0)
      top_adapters_12  = int(request.form.get('top_adapters_12', 0) or 0)
      top_adapters_16  = int(request.form.get('top_adapters_16', 0) or 0)
      contingency_units    = int(request.form.get('contingency_units', 0) or 0)
      contingency_overridden = request.form.get('contingency_overridden', '0')
      project_notes    = request.form.get('project_notes', '')
      shape_mode       = request.form.get('shape_mode', 'rectangle')
      quote_type       = 'market' if request.form.get('quote_type', 'distribution') == 'market' else 'distribution'

      # ── Hardcoded floor unit prices — update here on price change ──
      FLOOR_PRICES = {
          'base':      42.47,
          'side':      21.31,
          'bottom':    18.71,
          'pipe':      28.53,
          'adapter12': 96.54,
          'adapter16': 170.60,
      }

      # Pricing from form
      floor_cost         = float(request.form.get('floorCost', 0) or 0)
      subtotal           = float(request.form.get('totalAquaCellCost', 0) or 0)   # selling price (after markup)
      freight_cost       = float(request.form.get('freightCost', 0) or 0)
      total_with_freight = float(request.form.get('totalWithFreight', 0) or subtotal)
      freight_pct        = float(request.form.get('freightPct', 10) or 10)
      markup_pct         = float(request.form.get('markupPct', 0) or 0)

      MODULE_WID = 1.9685
      MODULE_LEN = 3.937

      if config == 'SC':
          layer_heights   = SC_LAYER_HEIGHTS
          void_ratio      = 0.95486
          side_multiplier = 1.312336
      else:
          layer_heights   = EX_LAYER_HEIGHTS
          void_ratio      = 0.92633
          side_multiplier = 1.509186351

      tank_height        = layer_heights[layers-1] if layers <= len(layer_heights) else layer_heights[-1]
      total_system_depth = base_stone + tank_height + cover_stone

      # Geometry
      if shape_mode == 'complex':
          complex_scaled_area = float(request.form.get('complex_scaled_area', 0) or 0)
          complex_tank_perim  = float(request.form.get('complex_tank_perim', 0) or 0)
          complex_known_dim   = float(request.form.get('complex_known_dim', 0) or 0)
          complex_excav_area  = float(request.form.get('complex_excav_area', 0) or 0)
          complex_excav_perim = float(request.form.get('complex_excav_perim', 0) or 0)
          other_dim    = complex_scaled_area / complex_known_dim if complex_known_dim > 0 else 0
          crates_known = math.floor(complex_known_dim / MODULE_WID) if complex_known_dim > 0 else 0
          crates_other = math.floor(other_dim / MODULE_LEN) if other_dim > 0 else 0
          snapped_known = crates_known * MODULE_WID
          snapped_other = crates_other * MODULE_LEN
          complex_gross_area = snapped_known * snapped_other

          # ── Void Space Entry ──────────────────────────────────
          vs = parse_void_spaces(request.form, perimeter_stone_width, tank_height)
          complex_tank_area = max(0.0, complex_gross_area - vs['total_area'])
          crates_per_layer  = max(0, crates_known * crates_other - vs['total_crates_layer'])
          effective_perim   = complex_tank_perim + (vs['total_perim'] if vs['active'] else 0.0)

          num_crates        = crates_per_layer * layers
          gross_tank_vol    = complex_tank_area * tank_height
          tank_storage      = gross_tank_vol * void_ratio
          tank_perim_calc   = effective_perim
          side_plates       = round(tank_perim_calc * (layers * side_multiplier) / 5.17)
          if config == 'SC':
              base_units    = num_crates
              bottom_plates = crates_per_layer
          else:
              base_units    = num_crates * 2
              bottom_plates = 0
          if complex_excav_area <= 0:
              complex_excav_area = (snapped_known + 2*perimeter_stone_width) * (snapped_other + 2*perimeter_stone_width)
          if complex_excav_perim <= 0:
              complex_excav_perim = complex_tank_perim + 8*perimeter_stone_width
          total_excavation_vol  = complex_excav_area * total_system_depth
          stone_envelope_volume = total_excavation_vol - gross_tank_vol
          void_fill_vol      = vs['fill_vol'] if vs['active'] else 0.0
          stone_storage_env  = max(0.0, stone_envelope_volume - void_fill_vol)
          total_stone_storage   = stone_storage_env * stone_void
          total_storage         = tank_storage + total_stone_storage
          geoTank  = round((2*complex_tank_area + effective_perim*tank_height) * (1 + geoWaste/100.0), 1)
          geoStone = round((2*complex_excav_area + complex_excav_perim*total_system_depth) * (1 + geoWaste/100.0), 1)
          used_perimeter = effective_perim
          tank_width     = round(snapped_known, 2)
          tank_length    = round(snapped_other, 2)
          tank_area      = round(complex_tank_area, 1)
      else:
          crates_wide = math.floor(known_width / MODULE_WID)
          crates_long = math.floor(known_length / MODULE_LEN)
          tank_width  = crates_wide * MODULE_WID
          tank_length = crates_long * MODULE_LEN
          tank_area   = round(tank_width * tank_length, 1)
          num_crates  = crates_wide * crates_long * layers
          gross_tank_vol = num_crates * (MODULE_WID * MODULE_LEN * tank_height / layers)
          tank_storage   = gross_tank_vol * void_ratio
          outer_width  = tank_width  + 2*perimeter_stone_width
          outer_length = tank_length + 2*perimeter_stone_width
          total_excavation_vol  = outer_width * outer_length * total_system_depth
          stone_envelope_volume = total_excavation_vol - gross_tank_vol
          total_stone_storage   = stone_envelope_volume * stone_void
          total_storage         = tank_storage + total_stone_storage
          used_perimeter  = 2 * (tank_width + tank_length)
          tank_perim_calc = used_perimeter
          side_plates     = round(tank_perim_calc * (layers * side_multiplier) / 5.17)
          if config == 'SC':
              base_units    = num_crates
              bottom_plates = crates_wide * crates_long
          else:
              base_units    = num_crates * 2
              bottom_plates = 0
          geoTank  = round((2*tank_width*tank_length + used_perimeter*tank_height) * (1 + geoWaste/100.0), 1)
          geoStone = round((outer_width*outer_length*2 + outer_width*total_system_depth*2 + outer_length*total_system_depth*2) * (1 + geoWaste/100.0), 1)
          vs                  = dict(_VOID_INERT)
          void_fill_vol       = 0.0

      geoTank_yd2  = round(geoTank  / 9, 0)
      geoStone_yd2 = round(geoStone / 9, 0)
      stone_yd3    = round(stone_envelope_volume * 1.10 / 27, 0)
      void_fill_yd3 = round((void_fill_vol if vs['active'] else 0.0) / 27, 1)

      # ── Geogrid quantities from UI inputs ──────────────────────────
      geogrid_top_yd2    = int(request.form.get('geogrid_top_yd2',    0) or 0)
      geogrid_bottom_yd2 = int(request.form.get('geogrid_bottom_yd2', 0) or 0)
      geogrid_total_yd2  = geogrid_top_yd2 + geogrid_bottom_yd2

      # ── Non-woven deduction: geogrid bottom substitutes for fabric on tank floor ──
      # Line A (tank-only non-woven) is reduced by the bottom geogrid area.
      # Line B (backfill envelope) is never affected.
      # Bottom-fabric toggles (default YES). NO = client does not want fabric on
      # that floor. Deduction is the REAL floor area (+ waste), not the typed
      # geogrid quantity, and is applied once even if geogrid AND toggle both apply.
      fabric_tank_bottom  = request.form.get('fabric_tank_bottom',  '1') != '0'
      fabric_stone_bottom = request.form.get('fabric_stone_bottom', '1') != '0'
      if shape_mode == 'complex':
          _tank_floor_raw  = complex_tank_area
          _stone_floor_raw = complex_excav_area
      else:
          _tank_floor_raw  = tank_width * tank_length
          _stone_floor_raw = outer_width * outer_length
      _tank_floor_yd2  = round(_tank_floor_raw  * (1 + geoWaste/100.0) / 9, 0)
      _stone_floor_yd2 = round(_stone_floor_raw * (1 + geoWaste/100.0) / 9, 0)
      _tank_floor_out  = (geogrid_bottom_yd2 > 0) or (not fabric_tank_bottom)
      geoTank_yd2_adj  = max(0, int(geoTank_yd2)  - (int(_tank_floor_yd2)  if _tank_floor_out        else 0))
      geoStone_yd2_adj = max(0, int(geoStone_yd2) - (int(_stone_floor_yd2) if not fabric_stone_bottom else 0))
      if geogrid_bottom_yd2 > 0:
          _nw_tank_scope = 'TANK ONLY — EXCL. BOTTOM: GEOGRID SUB.'
      elif not fabric_tank_bottom:
          _nw_tank_scope = 'TANK ONLY — EXCL. BOTTOM'
      else:
          _nw_tank_scope = 'TANK ONLY'
      nw_tank_label = f'NON-WOVEN GEOTEXTILE (MIN. 6 OZ./YD\u00b2) + {geoWaste}% WASTE ({_nw_tank_scope})'
      nw_stone_label = (
          f'NON-WOVEN GEOTEXTILE (MIN. 6 OZ./YD\u00b2) + {geoWaste}% WASTE (BACKFILL ONLY — EXCL. BOTTOM)'
          if not fabric_stone_bottom else
          f'NON-WOVEN GEOTEXTILE (MIN. 6 OZ./YD\u00b2) + {geoWaste}% WASTE (BACKFILL ONLY)'
      )

      # ── PVC / Geomembrane liner (line H) ───────────────────────────
      liner_on_tank   = request.form.get('liner_on_tank',   '0') == '1'
      liner_on_stone  = request.form.get('liner_on_stone',  '0') == '1'
      liner_tank_yd2  = int(request.form.get('liner_tank_yd2',  0) or 0)
      liner_stone_yd2 = int(request.form.get('liner_stone_yd2', 0) or 0)
      liner_total_yd2 = liner_tank_yd2 + liner_stone_yd2

      if liner_on_tank and liner_on_stone:
          liner_label = f'WATERTIGHT GEOMEMBRANE LINER (MIN. 30 MIL) \u2014 TANK + STONE ENVELOPE  [{liner_tank_yd2} SY TANK + {liner_stone_yd2} SY STONE]'
      elif liner_on_tank:
          liner_label = f'WATERTIGHT GEOMEMBRANE LINER (MIN. 30 MIL) \u2014 TANK ENVELOPE ONLY  (AQ-100-03.2)'
      elif liner_on_stone:
          liner_label = f'WATERTIGHT GEOMEMBRANE LINER (MIN. 30 MIL) \u2014 STONE BACKFILL ENVELOPE  (AQ-100-03.4)'
      else:
          liner_label = 'WATERTIGHT GEOMEMBRANE LINER (MIN. 30 MIL) \u2014 NOT SPECIFIED'

      # ── Liner protection non-woven (AQ-100-03.4 Note C) ────────────
      # The WT geomembrane requires non-woven on BOTH faces. The standard
      # tank wrap (Line A) / backfill envelope (Line B) already provides one
      # face, so each selected liner envelope adds exactly ONE matching
      # protection layer equal to that liner's yd^2 (waste already included
      # in liner_tank_yd2 / liner_stone_yd2). Mirrors the dashboard JS
      # (index.html: protYd2 = formLinerTankQty + formLinerStoneQty).
      liner_prot_yd2 = liner_tank_yd2 + liner_stone_yd2
      if liner_on_tank and liner_on_stone:
          liner_prot_label = (f'NON-WOVEN GEOTEXTILE (MIN. 6 OZ./YD\u00b2) + {geoWaste}% WASTE '
                              f'(LINER PROTECTION \u2014 TANK + STONE FACES, AQ-100-03.4)')
      elif liner_on_tank:
          liner_prot_label = (f'NON-WOVEN GEOTEXTILE (MIN. 6 OZ./YD\u00b2) + {geoWaste}% WASTE '
                              f'(LINER PROTECTION \u2014 TANK ENVELOPE FACE, AQ-100-03.4)')
      elif liner_on_stone:
          liner_prot_label = (f'NON-WOVEN GEOTEXTILE (MIN. 6 OZ./YD\u00b2) + {geoWaste}% WASTE '
                              f'(LINER PROTECTION \u2014 STONE ENVELOPE FACE, AQ-100-03.4)')
      else:
          liner_prot_label = (f'NON-WOVEN GEOTEXTILE (MIN. 6 OZ./YD\u00b2) + {geoWaste}% WASTE '
                              f'(LINER PROTECTION \u2014 AQ-100-03.4)')

      # ── Large diameter pipe connection (line F) ────────────────────
      _lp18   = int(request.form.get('large_pipe_18',   0) or 0)
      _lp24   = int(request.form.get('large_pipe_24',   0) or 0)
      _lp36   = int(request.form.get('large_pipe_36',   0) or 0)
      _lpgt36 = int(request.form.get('large_pipe_gt36', 0) or 0)
      large_pipe_qty  = _lp18 + _lp24 + _lp36 + _lpgt36 or int(request.form.get('large_pipe_qty', 0) or 0)
      large_pipe_desc = 'LARGE DIAMETER PIPE CONNECTION (18\u201336\u2033) \u2014 GEOTEXTILE BOOT / ABUTMENT'
      if config == 'SC':
          _q_layer_heights = SC_LAYER_HEIGHTS
          _q_void_ratio    = 0.95486
      else:
          _q_layer_heights = EX_LAYER_HEIGHTS
          _q_void_ratio    = 0.92633
      _q_ptrow_layers = ptrow_stack_layers(request.form.get('ptrow_layers', 1), layers)
      _q_ptrow_rows   = ptrow_row_count(request.form.get('ptrow_rows', 1))
      _q_ptrow_vol = round(MODULE_WID * MODULE_LEN * _q_layer_heights[_q_ptrow_layers - 1] * _q_void_ratio, 4)

      ptrow_enabled_q = request.form.get('ptrow_enabled', '0') == '1'
      ptrow_method_q  = request.form.get('ptrow_method', 'volume')
      ptrow_total_q   = 0

      if ptrow_method_q == 'flow':
          fi = 0
          while f'ptrow_flow_cfs_{fi}' in request.form:
              cfs = float(request.form.get(f'ptrow_flow_cfs_{fi}', 0) or 0)
              ptrow_total_q += math.ceil(cfs / 0.464) if cfs > 0 else 0
              fi += 1
      else:
          idx = 0
          while f'ptrow_wqv_{idx}' in request.form:
              wqv = float(request.form.get(f'ptrow_wqv_{idx}', 0) or 0)
              pct = float(request.form.get(f'ptrow_pct_{idx}', 10) or 10)
              ptrow_total_q += math.ceil(round(wqv * pct / 100.0, 2) / _q_ptrow_vol) if _q_ptrow_vol > 0 else 0
              idx += 1

      # ptrow_total_q = footprint positions required
      ptrow_woven_q  = ptrow_layout(ptrow_total_q if ptrow_enabled_q else 0, _q_ptrow_layers,
                                    _q_ptrow_rows, _q_layer_heights, geoWaste)['yd2']

      config_label = f'{config}-{layers}'   # e.g. SC-5
      generated_str = datetime.datetime.now().strftime('%m/%d/%Y')
      logo_path = os.path.join(app.static_folder, 'aquacell-logo.png')

      def money(v):
          return f'${v:,.2f}'

      # ── Build PDF using canvas (matching template layout) ────────
      buffer = io.BytesIO()
      c = _FootnoteCanvas(buffer, pagesize=letter,
                          footnote=_sc_extended_footnote([{'config': config, 'layers': layers}]))
      W, H = letter   # 612 x 792

      # ── Helpers local to quote ────────────────────────────────────
      QNY  = colors.HexColor('#003366')   # dark navy
      QRED = colors.HexColor('#c0392b')
      QGRN = colors.HexColor('#1a7a3a')
      QYLW = colors.HexColor('#f7dc6f')
      QLGY = colors.HexColor('#f2f2f2')
      QMGY = colors.HexColor('#d0d0d0')
      QTBL = colors.HexColor('#2980b9')

      LQ = 28   # left margin for quote
      RQ = 28   # right margin
      QW = W - LQ - RQ  # 556

      def q_rule(cy, thick=0.5, clr=QMGY):
          c.setStrokeColor(clr)
          c.setLineWidth(thick)
          c.line(LQ, cy, LQ + QW, cy)

      def q_rect(x, y, w, h, fill, stroke=None, stroke_clr=None, radius=0):
          c.setFillColor(fill)
          if stroke is not None and stroke_clr:
              c.setStrokeColor(stroke_clr)
              c.setLineWidth(stroke)
          if radius:
              c.roundRect(x, y, w, h, radius, fill=1, stroke=1 if stroke else 0)
          else:
              c.rect(x, y, w, h, fill=1, stroke=1 if stroke else 0)

      def q_text(x, y, text, font=_F_REG, size=8, color=BLACK, align='left'):
          c.setFont(font, size)
          c.setFillColor(color)
          if align == 'right':
              c.drawRightString(x, y, str(text))
          elif align == 'center':
              c.drawCentredString(x, y, str(text))
          else:
              c.drawString(x, y, str(text))

      # ════════════════════════════════════════
      #  HEADER BLOCK
      # ════════════════════════════════════════
      y = H - 28

      # Logo (top-left) — plain Wavin logo, no tagline
      if logo_path and os.path.exists(logo_path):
          try:
              img = ImageReader(logo_path)
              c.drawImage(img, LQ, y - 44, width=130, height=44,
                          preserveAspectRatio=True, mask='auto')
          except Exception:
              pass

      # "MATERIALS QUOTE" title (center)
      # Quote type suffix (Distribution / Market); font shrinks if needed so
      # the title stays clear of the logo and project-number box.
      _q_title = 'MATERIALS QUOTE: ' + ('MARKET' if quote_type == 'market' else 'DISTRIBUTION')
      _q_tsz = 20
      _q_max_w = 2 * min(W/2 - (LQ + 134), (W - RQ - 144) - W/2)
      while _q_tsz > 10 and c.stringWidth(_q_title, _F_HEAD, _q_tsz) > _q_max_w:
          _q_tsz -= 0.5
      q_text(W/2, y - 14, _q_title, _F_HEAD, _q_tsz, QNY, 'center')

      # Project number box (top-right)
      q_rect(W - RQ - 140, y - 52, 140, 52, QLGY)
      q_text(W - RQ - 70, y - 20, project_num if project_num else '—', _F_BOLD, 18, QNY, 'center')

      y -= 62

      # ── Project info grid ────────────────────────────────────────
      q_rule(y)
      y -= 4

      # Row 1
      q_text(LQ, y - 8, 'CLIENT:', _F_BOLD, 8, QNY)
      q_text(LQ + 48, y - 8, client or '—', _F_REG, 8, BLACK)
      q_text(W/2, y - 8, 'DATE', _F_BOLD, 8, QNY)
      q_text(W/2 + 36, y - 8, generated_str, _F_REG, 8, BLACK)

      # Row 2
      q_text(LQ, y - 20, 'PROJECT NAME:', _F_BOLD, 8, QNY)
      q_text(LQ + 78, y - 20, project_name or '—', _F_REG, 8, BLACK)
      q_text(W/2, y - 20, 'PREPARED BY:', _F_BOLD, 8, QNY)
      q_text(W/2 + 90, y - 20, estimator or '—', _F_REG, 8, BLACK)

      # Row 3
      q_text(LQ, y - 32, 'CITY:', _F_BOLD, 8, QNY)
      city_str = location.split(',')[0].strip() if location else '—'
      q_text(LQ + 48, y - 32, city_str, _F_REG, 8, BLACK)
      q_text(W/2, y - 32, 'EMAIL:', _F_BOLD, 8, QNY)
      q_text(W/2 + 50, y - 32, estimator_email or '—', _F_REG, 8, BLACK)

      # Row 4
      q_text(LQ, y - 44, 'STATE:', _F_BOLD, 8, QNY)
      state_str = location.split(',')[1].strip() if location and ',' in location else '—'
      q_text(LQ + 48, y - 44, state_str, _F_REG, 8, BLACK)

      # Row 5 — full-width Site Address (requested by CS for ordering/shipping)
      q_text(LQ, y - 56, 'SITE ADDRESS:', _F_BOLD, 8, QNY)
      q_text(LQ + 78, y - 56, site_address or '—', _F_REG, 8, BLACK)

      y -= 66
      q_rule(y)
      y -= 4

      # ── Notes banner (royal blue / white) ───────────────────────
      if project_notes.strip():
          q_rect(LQ, y - 14, QW, 14, QNY)
          q_text(W/2, y - 10, project_notes[:120], _F_BOLD, 7, WHITE, 'center')
          y -= 18

      # ── Spec summary row (Plans Dated removed) ───────────────────
      q_rect(LQ, y - 28, QW, 28, QLGY)
      col_w = QW / 4

      specs = [
          ('AREA',        f'{tank_area:,.0f} ft²'),
          ('PERIMETER',   f'{round(used_perimeter,1)} ft'),
          ('TANK HEIGHT', f'{round(tank_height,1)} ft'),
          ('MODEL TYPE',  config_label),
      ]
      for i, (lbl, val) in enumerate(specs):
          x = LQ + i * col_w
          q_text(x + 4, y - 10, lbl, _F_BOLD, 7, GRAY)
          q_text(x + 4, y - 22, val, _F_BOLD, 8.5, QNY)

      y -= 32

      # Storage required + tank volume highlight
      q_rect(LQ, y - 28, QW/2, 28, QNY)
      q_text(LQ + 6, y - 10, 'TOTAL PROJECT STORAGE REQUIRED', _F_BOLD, 7, WHITE)
      req_str = f'{min_storage:,.0f} FT\u00b3' if min_storage > 0 else 'NOT SPECIFIED'
      q_text(LQ + 6, y - 22, req_str, _F_BOLD, 11, QYLW)

      q_rect(LQ + QW/2, y - 28, QW/2, 28, QTBL)
      q_text(LQ + QW/2 + 6, y - 10, 'AQUACELL TANK VOLUME  (EXCLUDING STONE)', _F_BOLD, 7, WHITE)
      q_text(LQ + QW/2 + 6, y - 22, f'{tank_storage:,.0f} FT\u00b3', _F_BOLD, 11, WHITE)

      y -= 34

      # ════════════════════════════════════════
      #  SECTION 1: AQUACELL COMPONENTS
      # ════════════════════════════════════════
      q_rect(LQ, y - 14, QW, 14, QNY)
      q_text(W/2, y - 10, 'AQUACELL STORMWATER MANAGEMENT SYSTEM — COMPONENTS', _F_BOLD, 8.5, WHITE, 'center')
      y -= 14

      # Table header
      q_rect(LQ, y - 13, QW, 13, colors.HexColor('#1a5276'))
      col_ln  = LQ + 4
      col_pc  = LQ + 32
      col_ds  = LQ + 110
      col_qt  = LQ + QW - 140
      col_un  = LQ + QW - 80
      col_nt  = LQ + QW - 30

      for lbl, x in [('LINE', col_ln), ('PART CODES', col_pc), ('DESCRIPTION', col_ds),
                     ('QUANTITY', col_qt), ('UNITS', col_un), ('NOTES', col_nt)]:
          q_text(x, y - 9, lbl, _F_BOLD, 7, WHITE)
      y -= 13

      bom_rows = [
          ('1', '3091506',    'AQUACELL BASE UNIT',               base_units,      'EACH', ''),
          ('2', '2476600003', 'AQUACELL SIDE PLATE',               side_plates,     'EACH', ''),
          ('3', '2476600001', 'AQUACELL BOTTOM PLATE',             bottom_plates,   'EACH', ''),
          ('4', '2476631200', 'AQUACELL 8\u201312\u2033 PIPE CONNECTOR', pipe_connectors, 'EACH', ''),
          ('5', '3085857',    'AQUACELL TOP CONNECTOR (12\u2033)', top_adapters_12, 'EACH', ''),
          ('5', '2476842000', 'AQUACELL TOP CONNECTOR (16\u2033)', top_adapters_16, 'EACH', ''),
          ('6', '3091506',    'AQUACELL BASE UNITS \u2014 CONTINGENCY (PRICED AT SAME RATE)', contingency_units, 'EACH', ''),
      ]

      for i, (ln, pc, ds, qt, un, nt) in enumerate(bom_rows):
          shade = QLGY if i % 2 == 0 else WHITE
          q_rect(LQ, y - 13, QW, 13, shade)
          q_text(col_ln, y - 9, ln,       _F_REG, 7.5, BLACK)
          q_text(col_pc, y - 9, pc,       _F_REG, 7.5, BLACK)
          q_text(col_ds, y - 9, ds,       _F_REG, 7.5, BLACK)
          q_text(col_qt + 30, y - 9, str(qt) if qt else '0', _F_BOLD, 7.5, QNY, 'right')
          q_text(col_un, y - 9, un,       _F_REG, 7.5, BLACK)
          q_text(col_nt, y - 9, nt,       _F_REG, 6.5, GRAY)
          y -= 13

      # Pricing: cost per ft³ note + subtotal
      y -= 4
      q_rect(LQ, y - 13, QW - 120, 13, QLGY)
      # Pricing note — clean, no internal pricing exposed
      pricing_note = f'AquaCell system pricing based on project quantities and current pricing.'
      q_text(LQ + 4, y - 9, pricing_note, _F_OBL, 7, GRAY)

      q_rect(LQ + QW - 120, y - 13, 120, 13, QNY)
      q_text(LQ + QW - 4, y - 9, 'SUB-TOTAL', _F_BOLD, 7.5, WHITE, 'right')
      y -= 13
      q_rect(LQ + QW - 120, y - 13, 120, 13, QLGY)
      q_text(LQ + QW - 4, y - 9, money(subtotal), _F_BOLD, 8.5, QNY, 'right')
      y -= 18

      # ════════════════════════════════════════
      #  SECTION 2: PROVIDED BY OTHERS
      # ════════════════════════════════════════
      q_rect(LQ, y - 13, QW, 13, QRED)
      q_text(W/2, y - 9,
             'RECOMMENDED BY WAVIN — PROVIDED BY OTHERS  (ESTIMATES FOR REFERENCE ONLY — SUBJECT TO VERIFICATION)',
             _F_BOLD, 7, WHITE, 'center')
      y -= 13

      # Others table header — no part codes, no notes, letter line labels
      q_rect(LQ, y - 13, QW, 13, colors.HexColor('#922b21'))
      for lbl, x in [('LINE', col_ln), ('DESCRIPTION', col_pc),
                     ('QUANTITY', col_qt), ('UNITS', col_un)]:
          q_text(x, y - 9, lbl, _F_BOLD, 7, WHITE)
      y -= 13

      alpha = ['A','B','C','D','E','F','G','H','I','J']
      others_rows = [
          (nw_tank_label, geoTank_yd2_adj, 'SQ YD'),
          (nw_stone_label, geoStone_yd2_adj, 'SQ YD'),
          (f'WOVEN MONOFILAMENT GEOTEXTILE \u2014 PT-ROW\u2122 PRE-TREATMENT + {geoWaste}% WASTE',
           int(ptrow_woven_q), 'SQ YD'),
          (f'BIAXIAL GEOGRID (INTEGRALLY FORMED POLYPROPYLENE) + {geoWaste}% WASTE'
           + (f'  [TOP: {geogrid_top_yd2} SY + BOTTOM: {geogrid_bottom_yd2} SY]'
              if geogrid_top_yd2 > 0 and geogrid_bottom_yd2 > 0 else ''),
           geogrid_total_yd2, 'SQ YD'),
          ('CASTINGS FOR VENTING / INSPECTION PORTS / INLETS',
           top_adapters_12 + top_adapters_16, 'EACH'),
          (large_pipe_desc, large_pipe_qty, 'EACH'),
          ('STONE BACKFILL OR SELECT BACKFILL ESTIMATED FOR UG SYSTEM + 10%',
           int(stone_yd3), 'CU YD'),
          (liner_label, liner_total_yd2, 'SQ YD'),
      ]
      # Liner protection non-woven — only when a liner is actually specified.
      # Sits directly after Line H so the geomembrane and its required
      # protection fabric read as a pair on the quote.
      if liner_prot_yd2 > 0:
          others_rows.append((liner_prot_label, liner_prot_yd2, 'SQ YD'))
      if vs['active']:
          others_rows.append((
              'VOID FILL \u2014 BY OTHERS (NATIVE, STONE, OR MIX \u2014 NO STORAGE CREDIT)',
              int(round(void_fill_yd3)), 'CU YD'))

      def _row_letter(idx):
          # A..Z, then AA, AB, ... — never IndexErrors as rows are added.
          if idx < 26:
              return chr(ord('A') + idx)
          return chr(ord('A') + idx // 26 - 1) + chr(ord('A') + idx % 26)

      for i, (ds, qt, un) in enumerate(others_rows):
          shade = QLGY if i % 2 == 0 else WHITE
          rh = 20
          q_rect(LQ, y - rh, QW, rh, shade)
          q_text(col_ln, y - 10, _row_letter(i), _F_BOLD, 7.5, QNY)
          max_chars = 80
          if len(ds) <= max_chars:
              ds_line1, ds_line2 = ds, ''
          else:
              split_at = ds.rfind(' ', 0, max_chars)
              if split_at == -1:
                  split_at = max_chars
              ds_line1 = ds[:split_at]
              ds_line2 = ds[split_at+1:split_at+1+max_chars]
          q_text(col_pc, y - 8,  ds_line1, _F_REG, 7.5, BLACK)
          if ds_line2:
              q_text(col_pc, y - 16, ds_line2, _F_REG, 7.5, BLACK)
          q_text(col_qt + 30, y - 10, str(qt), _F_BOLD, 7.5, QNY, 'right')
          q_text(col_un, y - 10, un, _F_REG, 7.5, BLACK)
          y -= rh

      y -= 6

      # ════════════════════════════════════════
      #  TOTALS BLOCK
      # ════════════════════════════════════════
      totals = [
          ('AQUACELL SUB-TOTAL',     money(subtotal),            QNY,   QLGY),
          ('ESTIMATED TAXES*',       '$0.00  (TBD at purchase)', GRAY,  WHITE),
          (f'ESTIMATED FREIGHT* ({freight_pct:.1f}%)', money(freight_cost), colors.HexColor('#784212'), colors.HexColor('#fef9e7')),
          ('ESTIMATED TOTAL',        money(total_with_freight),  QGRN,  colors.HexColor('#eafaf1')),
      ]

      tot_label_w = 160
      tot_val_w   = 110
      tot_x_label = LQ + QW - tot_label_w - tot_val_w - 4
      tot_x_val   = LQ + QW - tot_val_w

      for lbl, val, fg, bg in totals:
          rh = 15
          q_rect(tot_x_label - 4, y - rh, tot_label_w + tot_val_w + 8, rh, bg)
          q_text(tot_x_label + tot_label_w - 4, y - 5, lbl, _F_BOLD, 8, fg, 'right')
          q_text(tot_x_val + tot_val_w - 4,     y - 5, val, _F_BOLD, 9, fg, 'right')
          q_rule(y - rh, thick=0.3, clr=QMGY)
          y -= rh

      y -= 8

      # ════════════════════════════════════════
      #  FOOTNOTES
      # ════════════════════════════════════════
      notes = [
          '*ESTIMATED TAXES & FREIGHT TO BE DETERMINED AT TIME OF PURCHASE',
          '*THIS QUOTE IS VALID FOR 30 DAYS FROM THE DATE OF ISSUANCE. SUBJECT TO CHANGE AFTER THIS DATE',
      ]

      for n in notes:
          q_text(W/2, y, n, _F_BOLD, 7, QRED, 'center')
          y -= 11

      y -= 6

      # ════════════════════════════════════════
      #  DISCLAIMER
      # ════════════════════════════════════════
      disc = (
          "Disclaimer: It is the responsibility of the Client that the technical advice provided by Wavin is "
          "reviewed and approved by a duly authorized hydraulic designer in your country. All recommendations "
          "and suggestions on the use of Wavin Products & additional accessories or materials are made without "
          "guarantee, express or implied or claim to accuracy as the conditions of use are beyond Wavin's "
          "control. The Client remains solely responsible that each product is fit for its intended purpose "
          "and the actual conditions for use are suitable. Wavin reserves the right to change products and "
          "specifications of its products without notice. Any Purchase Order between Wavin and Customer in "
          "respect of this quotation will be subject to Wavin's Terms and Conditions of Sale."
      )
      c.setFillColor(GRAY)
      c.setFont(_F_REG, 6.5)
      # Simple word-wrap at ~110 chars per line (safe, no canvas stringWidth)
      disc_words = disc.split()
      dlines = []
      dline  = ''
      for w in disc_words:
          test = (dline + ' ' + w).strip()
          if len(test) <= 118:
              dline = test
          else:
              if dline:
                  dlines.append(dline)
              dline = w
      if dline:
          dlines.append(dline)
      for dl in dlines:
          c.drawString(LQ, y, dl)
          y -= 9

      c.save()
      buffer.seek(0)
      safe_name    = (project_name or 'Quote').strip().replace(' ', '_')
      safe_num     = (project_num or '').strip().replace(' ', '_')
      name_parts   = '_'.join(filter(None, [safe_num, safe_name]))
      return send_file(buffer, as_attachment=True,
                       download_name=f'AquaCell_Quote_{name_parts}_{"Market" if quote_type == "market" else "Distribution"}_{datetime.datetime.now().strftime("%m%d%Y")}.pdf',
                       mimetype='application/pdf')

  except Exception as e:
      import traceback
      tb = traceback.format_exc()
      return f'<pre style="color:red;padding:20px">{tb}</pre>', 500


# ══════════════════════════════════════════════════════════════════
#  ROUTE: /download_price_csv  —  single-tank line-item pricing CSV
# ══════════════════════════════════════════════════════════════════
@app.route('/download_price_csv', methods=['POST'])
def download_price_csv():
    if not PRICING_ENABLED:
        abort(404)
    try:
        import csv, io as _io

        project_name    = request.form.get('project_name', '')
        project_num     = request.form.get('project_num', '')
        client          = request.form.get('client', '')
        location        = request.form.get('location', '')
        estimator       = request.form.get('estimator', '')
        estimator_email = request.form.get('estimator_email', '')
        generated_str   = datetime.datetime.now().strftime('%m/%d/%Y')

        p_base      = float(request.form.get('up_base',      42.47))
        p_side      = float(request.form.get('up_side',      21.31))
        p_bottom    = float(request.form.get('up_bottom',    18.71))
        p_pipe      = float(request.form.get('up_pipe',      28.53))
        p_adapter12 = float(request.form.get('up_adapter12', 96.54))
        p_adapter16 = float(request.form.get('up_adapter16', 170.60))
        markup_pct  = float(request.form.get('markup_pct', 0) or 0)
        markup_mult = 1 / (1 - markup_pct / 100) if markup_pct < 100 else 1

        freight_pct = float(request.form.get('freight_pct', 0) or 0)

        base_units       = int(request.form.get('bom_base_units',    0) or 0)
        side_plates      = int(request.form.get('bom_side_plates',   0) or 0)
        bottom_plates    = int(request.form.get('bom_bottom_plates', 0) or 0)
        pipe_connectors  = int(request.form.get('bom_pipe_conn',     0) or 0)
        top_adapters_12  = int(request.form.get('bom_top12',         0) or 0)
        top_adapters_16  = int(request.form.get('bom_top16',         0) or 0)
        contingency_units= int(request.form.get('contingency_units', 0) or 0)

        def sell(u): return u * markup_mult

        rows = [
            ('1', '3091506',    'AquaCell Base Unit',               base_units,       'EACH', p_base),
            ('2', '2476600003', 'AquaCell Side Plate',              side_plates,      'EACH', p_side),
            ('3', '2476600001', 'AquaCell Bottom Plate',            bottom_plates,    'EACH', p_bottom),
            ('4', '2476631200', 'AquaCell 8-12" Pipe Connector',   pipe_connectors,  'EACH', p_pipe),
            ('5', '3085857',    'AquaCell Top Connector (12")',    top_adapters_12,  'EACH', p_adapter12),
            ('5', '2476842000', 'AquaCell Top Connector (16")',    top_adapters_16,  'EACH', p_adapter16),
            ('6', '3091506',    'AquaCell Base Unit - Contingency', contingency_units,'EACH', p_base),
        ]

        out = _io.StringIO()
        w   = csv.writer(out)

        w.writerow(['AquaCell Order Pricing Export'])
        w.writerow(['Generated', generated_str])
        w.writerow(['Project Name', project_name])
        w.writerow(['Project #',    project_num])
        w.writerow(['Client',       client])
        w.writerow(['Location',     location])
        w.writerow(['Estimator',    estimator])
        w.writerow(['Email',        estimator_email])
        w.writerow([])
        w.writerow(['Line', 'Part #', 'Description', 'Qty', 'Unit',
                    'Floor Unit Price', 'Sell Unit Price', 'Extended Floor', 'Extended Sell'])

        for ln, part, desc, qty, unit, unit_floor in rows:
            if qty == 0:
                continue
            unit_sell = sell(unit_floor)
            w.writerow([ln, part, desc, qty, unit,
                        f'${unit_floor:,.2f}', f'${unit_sell:,.2f}',
                        f'${qty * unit_floor:,.2f}', f'${qty * unit_sell:,.2f}'])

        total_floor = sum(r[5] * r[3] for r in rows if r[3] > 0)
        total_sell  = sum(sell(r[5]) * r[3] for r in rows if r[3] > 0)
        freight_est = total_sell * freight_pct / 100
        w.writerow([])
        w.writerow(['', '', '', '', 'TOTAL FLOOR COST', '', '', f'${total_floor:,.2f}', ''])
        w.writerow(['', '', '', '', 'TOTAL SELL PRICE', '', '', '', f'${total_sell:,.2f}'])
        w.writerow(['', '', '', '', f'ESTIMATED FREIGHT ({freight_pct:.1f}%)', '', '', '', f'${freight_est:,.2f}'])

        out.seek(0)
        buf = io.BytesIO(out.getvalue().encode('utf-8'))
        safe_name  = (project_name or 'Quote').strip().replace(' ', '_')
        safe_num   = (project_num or '').strip().replace(' ', '_')
        name_parts = '_'.join(filter(None, [safe_num, safe_name]))
        return send_file(buf, as_attachment=True,
                         download_name=f'AquaCell_PriceExport_{name_parts}_{datetime.datetime.now().strftime("%m%d%Y")}.csv',
                         mimetype='text/csv')

    except Exception as e:
        import traceback
        return f'<pre style="color:red;padding:20px">{traceback.format_exc()}</pre>', 500


# ══════════════════════════════════════════════════════════════════
#  DETAIL SHEET EXPORTER — GitHub file listing (cached + authenticated)
# ══════════════════════════════════════════════════════════════════

def _github_headers():
    """Build request headers, injecting PAT when available."""
    h = {
        "Accept":     "application/vnd.github.v3+json",
        "User-Agent": "AquaCell-Calculator"
    }
    if GITHUB_PAT:
        h["Authorization"] = f"Bearer {GITHUB_PAT}"
    return h

@app.route('/api/details')
def api_details():
    """Return a cached, sorted list of PDF filenames from the GitHub Details folder."""
    import time
    global _details_cache, _details_cache_time

    # Serve from cache if still fresh
    if _details_cache and (time.time() - _details_cache_time) < _CACHE_TTL_SECONDS:
        return jsonify({"files": _details_cache, "cached": True})

    url = (
        f"https://api.github.com/repos/{GITHUB_OWNER}/{GITHUB_REPO}"
        f"/contents/{GITHUB_FOLDER}?ref={GITHUB_BRANCH}"
    )
    try:
        resp = requests.get(url, timeout=12, headers=_github_headers())
        resp.raise_for_status()
        files = sorted(
            f["name"] for f in resp.json()
            if isinstance(f, dict) and f.get("name", "").lower().endswith(".pdf")
        )
        _details_cache      = files
        _details_cache_time = time.time()
        return jsonify({"files": files, "cached": False})
    except Exception as exc:
        # Return stale cache rather than an error if we have one
        if _details_cache:
            return jsonify({"files": _details_cache, "cached": True, "warning": str(exc)})
        return jsonify({"error": str(exc), "files": []}), 500


# ══════════════════════════════════════════════════════════════════
#  DETAIL SHEET EXPORTER — merge selected PDFs into one download
# ══════════════════════════════════════════════════════════════════

@app.route('/download_details_pdf', methods=['POST'])
def download_details_pdf():
    """Fetch selected PDFs from GitHub raw and merge into a single PDF."""
    try:
        data     = request.get_json(force=True)
        selected = data.get('files', [])
        if not selected:
            return jsonify({"error": "No files selected"}), 400

        base_raw = (
            f"https://raw.githubusercontent.com/{GITHUB_OWNER}/{GITHUB_REPO}"
            f"/{GITHUB_BRANCH}/{GITHUB_FOLDER}/"
        )

        writer = PdfWriter()
        for filename in selected:
            raw_url = base_raw + filename
            r = requests.get(
                raw_url, timeout=30,
                headers=_github_headers()
            )
            r.raise_for_status()
            reader = PyPdfReader(BytesIO(r.content))
            for page in reader.pages:
                writer.add_page(page)

        output = BytesIO()
        writer.write(output)
        output.seek(0)

        date_str = datetime.datetime.now().strftime("%m%d%Y")
        return send_file(
            output,
            as_attachment=True,
            download_name=f"AquaCell_Details_{date_str}.pdf",
            mimetype="application/pdf"
        )
    except Exception as exc:
        import traceback
        return jsonify({"error": str(exc), "trace": traceback.format_exc()}), 500


# ══════════════════════════════════════════════════════════════════
#  INTERNAL DOCUMENT LIBRARY — Design Tools 4th tab (full internal set)
#  Separate from /api/details + /download_details_pdf (PDF-only Details
#  modal on index.html/multi_tank.html — left untouched) and from the
#  47-file client-facing allowlist on the external build. This lists
#  EVERY file in the GitHub Details folder, split by extension, for
#  internal estimators only. Uses /download_details_pdf for the
#  multi-select merge download so the merge logic isn't duplicated.
# ══════════════════════════════════════════════════════════════════

@app.route('/api/internal-doc-library')
def api_internal_doc_library():
    """Full Details-folder listing (all filetypes) for the internal Document Library tab."""
    import time
    global _internal_lib_cache, _internal_lib_cache_time

    if _internal_lib_cache and (time.time() - _internal_lib_cache_time) < _CACHE_TTL_SECONDS:
        files = _internal_lib_cache
    else:
        url = (
            f"https://api.github.com/repos/{GITHUB_OWNER}/{GITHUB_REPO}"
            f"/contents/{GITHUB_FOLDER}?ref={GITHUB_BRANCH}"
        )
        try:
            resp = requests.get(url, timeout=12, headers=_github_headers())
            resp.raise_for_status()
            files = sorted(
                f["name"] for f in resp.json()
                if isinstance(f, dict) and f.get("name")
            )
            _internal_lib_cache      = files
            _internal_lib_cache_time = time.time()
        except Exception as exc:
            if _internal_lib_cache:
                files = _internal_lib_cache
            else:
                return jsonify({"error": str(exc), "pdfs": [], "zips": [], "other": []}), 500

    pdfs  = [f for f in files if f.lower().endswith('.pdf')]
    zips  = [f for f in files if f.lower().endswith('.zip')]
    other = [f for f in files if not f.lower().endswith('.pdf') and not f.lower().endswith('.zip')]
    return jsonify({"pdfs": pdfs, "zips": zips, "other": other})


@app.route('/api/internal-doc-library/view/<path:filename>')
def api_internal_doc_library_view(filename):
    """Stream a single PDF from the Details folder inline for the library viewer."""
    if '/' in filename or '\\' in filename or not filename.lower().endswith('.pdf'):
        abort(404)
    raw_url = (
        f"https://raw.githubusercontent.com/{GITHUB_OWNER}/{GITHUB_REPO}"
        f"/{GITHUB_BRANCH}/{GITHUB_FOLDER}/{filename}"
    )
    r = requests.get(raw_url, timeout=30, headers=_github_headers())
    if r.status_code != 200:
        abort(404)
    return send_file(BytesIO(r.content), mimetype="application/pdf",
                      as_attachment=False, download_name=filename)


@app.route('/api/internal-doc-library/download/<path:filename>')
def api_internal_doc_library_download(filename):
    """Direct download for a single non-PDF file (ZIP or other) from the Details folder."""
    if '/' in filename or '\\' in filename:
        abort(404)
    raw_url = (
        f"https://raw.githubusercontent.com/{GITHUB_OWNER}/{GITHUB_REPO}"
        f"/{GITHUB_BRANCH}/{GITHUB_FOLDER}/{filename}"
    )
    r = requests.get(raw_url, timeout=30, headers=_github_headers())
    if r.status_code != 200:
        abort(404)
    mimetype = "application/zip" if filename.lower().endswith('.zip') else "application/octet-stream"
    return send_file(BytesIO(r.content), mimetype=mimetype,
                      as_attachment=True, download_name=filename)


if __name__ == '__main__':
    app.run(debug=True)



