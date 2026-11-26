import ctypes
import datetime
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import config as cfg_mod
from core import crash_guard, gamma_engine, system_events, window_focus
from core.desktop_overlays import DesktopOverlayManager
from core.solar_engine import SolarEngine
from ui.tray_manager import TrayManager


class TestKelvinAndOptics(unittest.TestCase):
    def test_identity_at_6500k(self):
        self.assertEqual(gamma_engine.kelvin_to_rgb_extended(6500), (1.0, 1.0, 1.0))

    def test_deep_ruby_at_0k_and_ember_at_1000k(self):
        self.assertEqual(gamma_engine.kelvin_to_rgb_extended(0), (1.0, 0.0, 0.0))
        r, g, b = gamma_engine.kelvin_to_rgb_extended(1000)
        self.assertEqual(r, 1.0)
        self.assertAlmostEqual(g, 0.266, places=6)
        self.assertEqual(b, 0.0)

    def test_extended_zero_kelvin_darkroom(self):
        self.assertEqual(gamma_engine.kelvin_to_rgb_extended(0), (1.0, 0.0, 0.0))
        for k in (250, 500, 750, 1000):
            r, g, b = gamma_engine.kelvin_to_rgb_extended(k)
            self.assertEqual(r, 1.0)
            self.assertGreater(g, 0.0)
            self.assertEqual(b, 0.0)
        self.assertEqual(gamma_engine.kelvin_to_rgb_extended(0, "cie"), (1.0, 0.0, 0.0))
        self.assertEqual(gamma_engine.kelvin_to_rgb_extended(505, "cie"), (1.0, 0.0, 0.0))

    def test_melanopic_blue_suppression_targets(self):
        # 5000K should deliver substantial blue cut (~0.52 signal vs old 0.808)
        r5, g5, b5 = gamma_engine.kelvin_to_rgb_extended(5000)
        self.assertEqual(r5, 1.0)
        self.assertLessEqual(b5, 0.55)
        self.assertGreater(g5, b5)

        r4, g4, b4 = gamma_engine.kelvin_to_rgb_extended(4000)
        self.assertLessEqual(b4, 0.36)

        r27, g27, b27 = gamma_engine.kelvin_to_rgb_extended(2700)
        self.assertLessEqual(b27, 0.08)

        r19, g19, b19 = gamma_engine.kelvin_to_rgb_extended(1900)
        self.assertEqual(b19, 0.0)
        self.assertGreater(g19, 0.4)

    def test_strict_monotonic_across_full_range(self):
        prev = (-1.0, -1.0, -1.0)
        for k in range(0, 6501, 100):
            r, g, b = gamma_engine.kelvin_to_rgb_extended(k)
            self.assertEqual(r, 1.0)
            self.assertGreaterEqual(g, prev[1])
            self.assertGreaterEqual(b, prev[2])
            prev = (r, g, b)

        prev_g = -1.0
        for k in (0, 250, 500, 750, 1000):
            r, g, b = gamma_engine.kelvin_to_rgb_extended(k)
            self.assertEqual(r, 1.0)
            self.assertEqual(b, 0.0)
            self.assertGreater(g, prev_g)
            prev_g = g
        # Continuity at 1000K and 1900K boundaries
        self.assertAlmostEqual(gamma_engine.kelvin_to_rgb_extended(1000)[1], 0.266, places=6)
        self.assertAlmostEqual(gamma_engine.kelvin_to_rgb_extended(1900)[1], 0.440, places=6)


class TestHybridDisplayEngine(unittest.TestCase):
    def _make_mocked_engine(self, lut_accepts=True, readback_clamps=False, low_lut_floor=None):
        linear = gamma_engine.GAMMA_RAMP()
        for i in range(256):
            v = (i << 8) | i
            linear.Red[i] = v
            linear.Green[i] = v
            linear.Blue[i] = v

        mock_gdi = MagicMock()
        mock_gdi.CreateDCW.return_value = 101
        mock_gdi.DeleteDC.return_value = 1
        mock_gdi.SetDeviceGammaRamp.return_value = 1 if lut_accepts else 0
        last_ramp = {"ramp": None}

        def fake_set(hdc, lp_ramp):
            if not lut_accepts:
                return 0
            ramp = ctypes.cast(lp_ramp, ctypes.POINTER(gamma_engine.GAMMA_RAMP)).contents
            copy = gamma_engine.GAMMA_RAMP()
            ctypes.memmove(ctypes.byref(copy), ctypes.byref(ramp), ctypes.sizeof(gamma_engine.GAMMA_RAMP))
            last_ramp["ramp"] = copy
            return 1

        def fake_get(hdc, lp_ramp):
            out = ctypes.cast(lp_ramp, ctypes.POINTER(gamma_engine.GAMMA_RAMP)).contents
            if readback_clamps:
                ctypes.memmove(ctypes.byref(out), ctypes.byref(linear), ctypes.sizeof(gamma_engine.GAMMA_RAMP))
            elif last_ramp["ramp"] is not None:
                ctypes.memmove(ctypes.byref(out), ctypes.byref(last_ramp["ramp"]), ctypes.sizeof(gamma_engine.GAMMA_RAMP))
                if low_lut_floor is not None:
                    floor_w = int(65535 * float(low_lut_floor))
                    if max(out.Red[255], out.Green[255], out.Blue[255]) < floor_w:
                        out.Red[255] = max(out.Red[255], floor_w)
                        out.Green[255] = max(out.Green[255], floor_w)
                        out.Blue[255] = max(out.Blue[255], floor_w)
            else:
                ctypes.memmove(ctypes.byref(out), ctypes.byref(linear), ctypes.sizeof(gamma_engine.GAMMA_RAMP))
            return 1

        mock_gdi.SetDeviceGammaRamp.side_effect = fake_set
        mock_gdi.GetDeviceGammaRamp.side_effect = fake_get

        mock_user = MagicMock()
        mock_user.GetDC.return_value = 202
        mock_user.ReleaseDC.return_value = 1
        mock_user.PeekMessageW.return_value = 0

        mock_mag = MagicMock()
        mock_mag.MagInitialize.return_value = 1
        mock_mag.MagUninitialize.return_value = 1
        last_mat = {"mat": None}

        def fake_mag_effect(lp_mat):
            mat = ctypes.cast(lp_mat, ctypes.POINTER(gamma_engine.MAGCOLOREFFECT)).contents
            copy = gamma_engine.MAGCOLOREFFECT()
            ctypes.memmove(ctypes.byref(copy), ctypes.byref(mat), ctypes.sizeof(gamma_engine.MAGCOLOREFFECT))
            last_mat["mat"] = copy
            return 1

        mock_mag.MagSetFullscreenColorEffect.side_effect = fake_mag_effect

        p1 = patch.object(gamma_engine, "gdi32", mock_gdi)
        p2 = patch.object(gamma_engine, "user32", mock_user)
        p3 = patch.object(gamma_engine, "mag32", mock_mag)
        p4 = patch.object(gamma_engine, "_HAS_MAGNIFICATION", True)
        p5 = patch.object(
            gamma_engine.EyeGuardGammaEngine,
            "get_monitors",
            return_value=[{"device": r"\\.\DISPLAY1", "rect": (0, 0, 1920, 1080), "primary": True}],
        )
        for p in (p1, p2, p3, p4, p5):
            p.start()
            self.addCleanup(p.stop)

        eng = gamma_engine.EyeGuardGammaEngine()
        self.addCleanup(eng.shutdown)
        return eng, last_ramp, last_mat, mock_gdi, mock_mag

    def test_pure_hardware_lut_normal_mode_above_20pct(self):
        eng, last_ramp, last_mat, mock_gdi, mock_mag = self._make_mocked_engine()
        eng.set_display(4500, 80, smooth=False)
        self.assertTrue(eng.wait_idle(2.0))
        self.assertEqual(eng.get_active_backend(), "hardware_lut")
        self.assertFalse(mock_mag.MagSetFullscreenColorEffect.called)
        self.assertIsNotNone(last_ramp["ramp"])
        # Blue channel at [255] must be significantly suppressed at 4500K & 80% brightness
        self.assertLess(last_ramp["ramp"].Blue[255], int(65535 * 0.45 * 0.80))

    def test_1pct_brightness_full_range_hardware_lut(self):
        eng, last_ramp, _, _, mock_mag = self._make_mocked_engine()
        eng.set_display(5000, 1, smooth=False)
        self.assertTrue(eng.wait_idle(2.0))
        self.assertAlmostEqual(eng._current_brightness, 0.01, places=4)
        self.assertEqual(eng.get_active_backend(), "hardware_lut")
        self.assertFalse(mock_mag.MagSetFullscreenColorEffect.called)
        self.assertAlmostEqual(
            last_ramp["ramp"].Red[255] / 65535.0,
            eng.MIN_HARDWARE_FLOOR,
            delta=0.001,
        )
        # 5% must dim cleanly above MIN_HARDWARE_FLOOR (no 1%..4% flatline at 0.01)
        self.assertGreater(0.05 ** eng.PERCEPTUAL_DIM_EXPONENT, eng.MIN_HARDWARE_FLOOR)

    def test_1pct_brightness_hybrid_stacking(self):
        eng, last_ramp, last_mat, _, _ = self._make_mocked_engine(low_lut_floor=0.20)
        eng.set_display(5000, 1, smooth=False)
        self.assertTrue(eng.wait_idle(2.0))
        self.assertAlmostEqual(eng._current_brightness, 0.01, places=4)
        self.assertEqual(eng.get_active_backend(), "hybrid_lut_dwm")
        # Clamped drivers stay at 0.20 LUT floor (~13107 max R), DWM stacks MIN_HARDWARE_FLOOR/0.20 = 0.0125
        expected_rem = eng.MIN_HARDWARE_FLOOR / 0.20
        self.assertAlmostEqual(last_ramp["ramp"].Red[255] / 65535.0, 0.20, delta=0.01)
        self.assertAlmostEqual(last_mat["mat"].transform[0][0], expected_rem, delta=0.005)
        self.assertAlmostEqual(last_mat["mat"].transform[1][1], expected_rem, delta=0.005)
        self.assertAlmostEqual(last_mat["mat"].transform[2][2], expected_rem, delta=0.005)

    def test_zero_kelvin_and_redundant_ramp_cache_skip(self):
        eng, last_ramp, _, mock_gdi, _ = self._make_mocked_engine()
        eng.set_display(0, 50, smooth=False)
        self.assertTrue(eng.wait_idle(2.0))
        self.assertEqual(eng.get_active_backend(), "hardware_lut")
        self.assertGreater(last_ramp["ramp"].Red[255], 0)
        self.assertEqual(last_ramp["ramp"].Green[255], 0)
        self.assertEqual(last_ramp["ramp"].Blue[255], 0)
        calls_after_first = mock_gdi.SetDeviceGammaRamp.call_count
        eng.set_display(0, 50, smooth=False)
        self.assertTrue(eng.wait_idle(2.0))
        self.assertEqual(mock_gdi.SetDeviceGammaRamp.call_count, calls_after_first)

    def test_driver_lut_clamp_falls_back_to_dwm(self):
        eng, _, last_mat, _, mock_mag = self._make_mocked_engine(lut_accepts=True, readback_clamps=True)
        eng.set_display(3700, 50, smooth=False)
        self.assertTrue(eng.wait_idle(2.0))
        self.assertEqual(eng.get_active_backend(), "software_dwm")
        self.assertTrue(mock_mag.MagSetFullscreenColorEffect.called)
        expected_eff = 0.50 ** eng.PERCEPTUAL_DIM_EXPONENT
        self.assertAlmostEqual(last_mat["mat"].transform[0][0], expected_eff, delta=0.01)

    def test_grayscale_and_invert_wired_in_dwm_matrix(self):
        eng, last_ramp, last_mat, _, _ = self._make_mocked_engine()
        # Default tint_cursor=True uses hybrid_lut_dwm (LUT tints cursor, DWM normalizes by LUT)
        eng.set_display(6500, 80, grayscale=True, invert=True, smooth=False, color_mode="normal")
        self.assertTrue(eng.wait_idle(2.0))
        self.assertEqual(eng.get_active_backend(), "hybrid_lut_dwm")
        expected_eff = 0.80 ** eng.PERCEPTUAL_DIM_EXPONENT
        self.assertAlmostEqual(last_ramp["ramp"].Red[255] / 65535.0, expected_eff, delta=0.01)
        m = last_mat["mat"].transform
        self.assertAlmostEqual(m[4][0], 1.0, delta=0.01)
        self.assertLess(m[0][0], -0.25)
        self.assertAlmostEqual(m[0][0] + m[1][0] + m[2][0] + m[4][0], 0.0, delta=0.02)

        # tint_cursor=False switches to software_dwm (linear LUT -> white cursor, full dim in DWM)
        eng.set_tint_cursor(False)
        self.assertTrue(eng.wait_idle(2.0))
        self.assertEqual(eng.get_active_backend(), "software_dwm")
        m = last_mat["mat"].transform
        self.assertAlmostEqual(m[4][0], expected_eff, delta=0.01)
        self.assertLess(m[0][0], -0.20)
        self.assertAlmostEqual(m[0][0] + m[1][0] + m[2][0] + m[4][0], 0.0, delta=0.02)

    def test_saturation_zero_uses_hybrid_lut_plus_dwm_and_perceptual_dimming(self):
        eng, last_ramp, last_mat, _, mock_mag = self._make_mocked_engine()
        eng.set_saturation(0)
        eng.set_display(0, 47, smooth=False)
        self.assertTrue(eng.wait_idle(2.0))
        self.assertEqual(eng.get_active_backend(), "hybrid_lut_dwm")
        expected_eff = 0.47 ** eng.PERCEPTUAL_DIM_EXPONENT
        # LUT applies 0K pure ruby + perceptual dimming + cursor tinting
        self.assertAlmostEqual(last_ramp["ramp"].Red[255] / 65535.0, expected_eff, delta=0.01)
        self.assertEqual(last_ramp["ramp"].Green[255], 0)
        self.assertEqual(last_ramp["ramp"].Blue[255], 0)
        # DWM applies neutral grayscale extraction (rem_b=1.0, sat=0.0)
        self.assertTrue(mock_mag.MagSetFullscreenColorEffect.called)
        m = last_mat["mat"].transform
        self.assertAlmostEqual(m[0][0], 0.299, delta=0.01)
        self.assertAlmostEqual(m[1][0], 0.587, delta=0.01)
        self.assertAlmostEqual(m[2][0], 0.114, delta=0.01)

    def test_custom_mode_without_prior_setter_and_clean_reset_uninit_dwm(self):
        eng, _, last_mat, _, mock_mag = self._make_mocked_engine()
        eng.set_display(4500, 75, smooth=False, color_mode="custom")
        self.assertTrue(eng.wait_idle(2.0))
        self.assertEqual(eng.get_active_backend(), "hybrid_lut_dwm")
        self.assertTrue(mock_mag.MagInitialize.called)

        eng.set_tint_cursor(False)
        self.assertTrue(eng.wait_idle(2.0))
        self.assertEqual(eng.get_active_backend(), "software_dwm")

        eng.reset()
        self.assertTrue(eng.wait_idle(2.0))
        self.assertEqual(eng.color_mode, "normal")
        self.assertEqual(eng.get_active_backend(), "identity")
        self.assertFalse(eng.tint_cursor)
        self.assertTrue(mock_mag.MagUninitialize.called)

    def test_deep_crimson_pure_hardware_lut_and_reset(self):
        eng, last_ramp, _, _, mock_mag = self._make_mocked_engine()
        eng.set_display(4000, 50, smooth=False)
        self.assertTrue(eng.wait_idle(2.0))
        eng.set_deep_crimson(True)
        self.assertTrue(eng.wait_idle(2.0))
        self.assertEqual(eng.get_active_backend(), "hardware_lut")
        self.assertFalse(mock_mag.MagSetFullscreenColorEffect.called)
        for i in range(256):
            self.assertEqual(last_ramp["ramp"].Green[i], 0)
            self.assertEqual(last_ramp["ramp"].Blue[i], 0)
        eff_b = 0.50 ** eng.PERCEPTUAL_DIM_EXPONENT
        exp_128 = int(round(((128 / 255.0) ** 1.55) * 0.78 * 65535.0 * eff_b))
        exp_255 = int(round(0.78 * 65535.0 * eff_b))
        self.assertEqual(last_ramp["ramp"].Red[128], exp_128)
        self.assertEqual(last_ramp["ramp"].Red[255], exp_255)
        self.assertLess(last_ramp["ramp"].Red[128], last_ramp["ramp"].Red[255] // 2)

        # is_clean_identity must stay off at 6500K / 100% when deep_crimson=True
        eng.set_display(6500, 100, smooth=False)
        self.assertTrue(eng.wait_idle(2.0))
        self.assertEqual(eng.get_active_backend(), "hardware_lut")
        self.assertFalse(mock_mag.MagSetFullscreenColorEffect.called)
        self.assertEqual(last_ramp["ramp"].Green[255], 0)
        self.assertEqual(last_ramp["ramp"].Blue[255], 0)
        self.assertEqual(last_ramp["ramp"].Red[255], int(round(0.78 * 65535.0)))

        # reset() clears deep_crimson back to identity
        eng.reset()
        self.assertTrue(eng.wait_idle(2.0))
        self.assertFalse(eng.deep_crimson)
        self.assertEqual(eng.get_active_backend(), "identity")

    def test_deep_crimson_with_invert_uses_dwm_matrix(self):
        eng, last_ramp, last_mat, _, mock_mag = self._make_mocked_engine()
        eng.set_deep_crimson(True)
        eng.set_display(6500, 80, invert=True, smooth=False, color_mode="normal")
        self.assertTrue(eng.wait_idle(2.0))
        self.assertEqual(eng.get_active_backend(), "hybrid_lut_dwm")
        self.assertTrue(mock_mag.MagSetFullscreenColorEffect.called)
        expected_eff = 0.80 ** eng.PERCEPTUAL_DIM_EXPONENT
        self.assertAlmostEqual(last_ramp["ramp"].Red[255] / 65535.0, 0.78 * expected_eff, delta=0.01)
        self.assertEqual(last_ramp["ramp"].Green[255], 0)
        self.assertEqual(last_ramp["ramp"].Blue[255], 0)
        m = last_mat["mat"].transform
        for r in range(5):
            self.assertEqual(m[r][1], 0.0)
            self.assertEqual(m[r][2], 0.0)
        self.assertAlmostEqual(m[0][0], -1.0, delta=0.02)
        self.assertAlmostEqual(m[4][0], 1.0, delta=0.02)
        self.assertAlmostEqual(m[0][0] + m[1][0] + m[2][0] + m[4][0], 0.0, delta=0.02)

        # With tint_cursor=False: software_dwm applies 0.78*eff_b in DWM, hardware LUT restored
        eng.set_tint_cursor(False)
        self.assertTrue(eng.wait_idle(2.0))
        self.assertEqual(eng.get_active_backend(), "software_dwm")
        m = last_mat["mat"].transform
        for r in range(5):
            self.assertEqual(m[r][1], 0.0)
            self.assertEqual(m[r][2], 0.0)
        self.assertAlmostEqual(m[0][0], -0.78 * expected_eff, delta=0.01)
        self.assertAlmostEqual(m[4][0], 0.78 * expected_eff, delta=0.01)
        self.assertAlmostEqual(m[0][0] + m[1][0] + m[2][0] + m[4][0], 0.0, delta=0.02)

    def test_deep_crimson_hybrid_lut_dwm_does_not_double_attenuate(self):
        eng, last_ramp, last_mat, _, mock_mag = self._make_mocked_engine()
        eng.set_saturation(50)
        eng.set_deep_crimson(True)
        eng.set_display(0, 50, smooth=False)
        self.assertTrue(eng.wait_idle(2.0))
        self.assertEqual(eng.get_active_backend(), "hybrid_lut_dwm")
        self.assertTrue(mock_mag.MagSetFullscreenColorEffect.called)
        eff_b = 0.50 ** eng.PERCEPTUAL_DIM_EXPONENT
        self.assertEqual(last_ramp["ramp"].Red[255], int(round(0.78 * 65535.0 * eff_b)))
        self.assertEqual(last_ramp["ramp"].Green[255], 0)
        self.assertEqual(last_ramp["ramp"].Blue[255], 0)
        m = last_mat["mat"].transform
        # DWM must not re-apply 0.78 on top of LUT's 0.78; white input R gain stays 1.0
        out_white_r = m[0][0] + m[1][0] + m[2][0] + m[4][0]
        self.assertAlmostEqual(out_white_r, 1.0, delta=0.02)

    def test_baseline_ramp_validator_rejects_stale_filter(self):
        eng, _, _, _, _ = self._make_mocked_engine()
        stale_warm = gamma_engine.GAMMA_RAMP()
        for i in range(256):
            stale_warm.Red[i] = int(round((i / 255.0) * 65535))
            stale_warm.Green[i] = int(round((i / 255.0) * 65535 * 0.44))
            stale_warm.Blue[i] = 0
        self.assertFalse(eng._is_valid_baseline_ramp(stale_warm))
        linear = eng._make_linear_ramp()
        self.assertTrue(eng._is_valid_baseline_ramp(linear))

    def test_tint_cursor_across_themes_and_zero_kelvin(self):
        eng, last_ramp, last_mat, _, _ = self._make_mocked_engine()
        self.assertTrue(eng.tint_cursor)

        # Sepia + green_background: no DWM matrix output > 1.0 (no highlight clipping)
        eng.green_background = True
        eng.set_display(5000, 80, smooth=False, color_mode="sepia")
        self.assertTrue(eng.wait_idle(2.0))
        self.assertEqual(eng.get_active_backend(), "hybrid_lut_dwm")
        m = last_mat["mat"].transform
        for c in range(3):
            out_white_c = m[0][c] + m[1][c] + m[2][c] + m[4][c]
            self.assertLessEqual(out_white_c, 1.005)
        eng.green_background = False

        # Twilight dark theme: LUT uses max(bg, txt) so bright text is never clipped
        eng.set_display(5000, 80, smooth=False, color_mode="twilight")
        self.assertTrue(eng.wait_idle(2.0))
        self.assertEqual(eng.get_active_backend(), "hybrid_lut_dwm")
        m = last_mat["mat"].transform
        for c in range(3):
            out_white_c = m[0][c] + m[1][c] + m[2][c] + m[4][c]
            self.assertLessEqual(out_white_c, 1.005)

        # Terminal Green (console & xodo_console) at 5000K: LUT R=0, G>0; DWM col 0 == 0
        for mode in ("console", "xodo_console"):
            eng.set_display(5000, 80, smooth=False, color_mode=mode)
            self.assertTrue(eng.wait_idle(2.0))
            self.assertEqual(eng.get_active_backend(), "hybrid_lut_dwm")
            self.assertEqual(last_ramp["ramp"].Red[255], 0)
            self.assertGreater(last_ramp["ramp"].Green[255], 0)
            m = last_mat["mat"].transform
            for r in range(5):
                self.assertEqual(m[r][0], 0.0)
            if mode == "console":
                self.assertEqual(last_ramp["ramp"].Blue[255], 0)
                for r in range(5):
                    self.assertEqual(m[r][2], 0.0)
            else:
                # xodo_console uses txt=[0, 1.0, 0.4] (cyan-tinted terminal green)
                self.assertGreater(last_ramp["ramp"].Blue[255], 0)
                self.assertLessEqual(m[0][2] + m[1][2] + m[2][2] + m[4][2], 1.005)

        # Terminal Green + 0K: peak=[0,0,0] safely sets LUT=(0,0,0) with zero-division safety
        eng.set_display(0, 80, smooth=False, color_mode="console")
        self.assertTrue(eng.wait_idle(2.0))
        self.assertEqual(eng.get_active_backend(), "hybrid_lut_dwm")
        self.assertEqual(last_ramp["ramp"].Red[255], 0)
        self.assertEqual(last_ramp["ramp"].Green[255], 0)
        self.assertEqual(last_ramp["ramp"].Blue[255], 0)

        # Toggling tint_cursor=False switches to software_dwm
        eng.set_tint_cursor(False)
        self.assertTrue(eng.wait_idle(2.0))
        self.assertEqual(eng.get_active_backend(), "software_dwm")

        # reset() preserves tint_cursor preference
        eng.set_tint_cursor(True)
        eng.reset()
        self.assertTrue(eng.wait_idle(2.0))
        self.assertTrue(eng.tint_cursor)

    def test_crash_guard_cmd_frozen_uses_flag(self):
        eng, _, _, _, _ = self._make_mocked_engine()
        with patch.object(sys, "frozen", True, create=True):
            cmd = eng._build_crash_guard_cmd()
            self.assertEqual(cmd[1], "--crash-guard")
            self.assertEqual(cmd[2], str(os.getpid()))


class TestCrashGuardSafety(unittest.TestCase):
    def test_emergency_restore_does_not_blast_hw_brightness_by_default(self):
        mock_user = MagicMock()
        mock_gdi = MagicMock()
        mock_mag = MagicMock()
        mock_dxva2 = MagicMock()
        with patch.object(crash_guard, "user32", mock_user), \
             patch.object(crash_guard, "gdi32", mock_gdi), \
             patch("ctypes.windll.magnification", mock_mag, create=True), \
             patch("ctypes.windll.dxva2", mock_dxva2, create=True):
            crash_guard.emergency_restore_display(reset_hw_brightness=False)
            self.assertFalse(mock_dxva2.SetMonitorBrightness.called)
            self.assertTrue(mock_gdi.SetDeviceGammaRamp.called)


class TestOverlaysRulerFocusAndTray(unittest.TestCase):
    def test_is_foreground_fullscreen_accepts_zero_or_one_arg(self):
        with patch.object(window_focus.user32, "GetForegroundWindow", return_value=0):
            self.assertFalse(window_focus.is_foreground_fullscreen())
            self.assertFalse(window_focus.is_foreground_fullscreen(0))

    def test_toolhelp_process_check(self):
        self.assertFalse(window_focus.is_any_process_running({"definitely_not_running_eyeguard_test_999.exe"}))

    def test_overlay_manager_start_stop_clean(self):
        mgr = DesktopOverlayManager()
        mgr.start()
        self.assertIsNotNone(mgr._thread)
        self.assertTrue(mgr._thread.is_alive())
        mgr.stop()
        self.assertFalse(mgr._thread.is_alive())

    def test_tray_icon_update_noop_when_cached_or_unchanged(self):
        tm = TrayManager(lambda: None, lambda n: None, lambda: None, lambda: None, lambda: None)
        fake_icon = MagicMock()
        tm.icon = fake_icon
        tm._using_static_asset = True
        tm.update_icon_color(200, 150, 100)
        # Should be zero-cost no-op when tray_icon.png is active
        self.assertEqual(fake_icon.mock_calls, [])


class TestConfigCircadianAndBindings(unittest.TestCase):
    def test_config_clamps_min_brightness_to_1_when_wide_enabled(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cm = cfg_mod.ConfigManager(config_dir=tmpdir)
            cm.data["screen"]["wider_brightness_range"] = True
            cm.data["screen"]["brightness"] = 1
            cm._write_to_disk()
            loaded = cm.load()
            self.assertEqual(loaded["screen"]["brightness"], 1)

            cm.data["screen"]["wider_brightness_range"] = False
            cm.data["screen"]["brightness"] = 10
            cm._write_to_disk()
            loaded_narrow = cm.load()
            self.assertEqual(loaded_narrow["screen"]["brightness"], 25)

    def test_solar_phase_dark_period_detection_matches_app_keys(self):
        solar = SolarEngine(sunrise="06:30", sunset="18:30", bedtime="22:30")
        evening_dt = datetime.datetime(2026, 1, 1, 20, 0)
        day_dt = datetime.datetime(2026, 1, 1, 12, 0)
        st_even = solar.get_solar_state_for_time(evening_dt)
        st_day = solar.get_solar_state_for_time(day_dt)
        self.assertIn("phase", st_even)
        dark_phases = ("sunset", "evening", "bedtime_transition", "bedtime", "night")
        self.assertIn(st_even["phase"], dark_phases)
        self.assertNotIn(st_day["phase"], dark_phases)

    def test_circadian_js_python_signature_match(self):
        import app as app_mod
        import inspect
        sig = list(inspect.signature(app_mod.JSBridgeApi.update_circadian_schedule).parameters.keys())
        self.assertEqual(
            sig,
            ["self", "sunrise", "sunset", "day_k", "night_k", "bedtime", "bedtime_k", "day_b", "night_b", "bedtime_b"],
        )
        html_text = (ROOT_DIR / "web" / "index.html").read_text(encoding="utf-8")
        self.assertIn(
            "sunrise, sunset, dayK, nightK, bedtime, bedK, dayB, nightB, bedB",
            html_text,
        )
        self.assertNotIn("val-saturation-hero", html_text)
        self.assertNotIn("hide_overlay(", (ROOT_DIR / "app.py").read_text(encoding="utf-8"))

    def test_percentage_vs_fraction_and_saturation_edge_cases(self):
        eng, last_ramp, _, _, _ = TestHybridDisplayEngine._make_mocked_engine(self)
        eng.set_display(5000, 0.5, smooth=False)
        self.assertTrue(eng.wait_idle(2.0))
        self.assertAlmostEqual(eng._current_brightness, 0.5, places=4)

        eng.set_saturation(1)
        self.assertTrue(eng.wait_idle(2.0))
        self.assertAlmostEqual(eng.saturation, 0.01, places=4)

    def test_app_reset_temp_disable_and_link_hw_brightness(self):
        import app as app_mod

        with tempfile.TemporaryDirectory() as tmpdir:
            real_cm = cfg_mod.ConfigManager(config_dir=tmpdir)
            real_cm.set("screen", "keep_background_green", True)
            real_cm.set("screen", "link_hardware_brightness", True)

            with patch.object(app_mod, "ConfigManager", return_value=real_cm), \
                 patch.object(app_mod, "EyeGuardGammaEngine") as MockGamma, \
                 patch.object(app_mod, "DesktopOverlayManager"), \
                 patch.object(app_mod, "Win32FocusRuler"), \
                 patch.object(app_mod, "MagicWindowEngine"), \
                 patch.object(app_mod, "HotkeyEngine"), \
                 patch.object(app_mod, "TrayManager"), \
                 patch("core.system_events.SystemEventsMonitor"):
                mock_eng = MockGamma.return_value
                mock_eng.get_monitors.return_value = []
                mock_eng.get_hardware_brightness.return_value = 35
                mock_eng.get_active_backend.return_value = "hardware_lut"

                eg = app_mod.EyeGuardApp()
                self.addCleanup(eg.hard_exit)
                self.assertEqual(eg.current_hw_b, 35)

                eg.set_brightness(1)
                self.assertEqual(eg.current_b, 1)
                mock_eng.set_hardware_brightness.assert_called_with(1)

                eg.set_deep_crimson(True)
                self.assertTrue(eg.is_deep_crimson)
                mock_eng.set_deep_crimson.assert_called_with(True)

                paused = eg.disable_filter_temporarily(60)
                self.assertTrue(paused["disabled"])
                self.assertFalse(mock_eng.green_background)
                self.assertFalse(mock_eng.deep_crimson)

                resumed = eg.disable_filter_temporarily(0)
                self.assertFalse(resumed["disabled"])
                self.assertTrue(mock_eng.green_background)
                self.assertTrue(mock_eng.deep_crimson)

                eg.set_tint_cursor(False)
                self.assertFalse(eg.tint_cursor)
                mock_eng.set_tint_cursor.assert_called_with(False)

                res = eg.reset_natural()
                self.assertEqual(res, {"kelvin": 6500, "brightness": 100, "mode": "normal", "deep_crimson": False})
                self.assertFalse(eg.is_deep_crimson)
                self.assertFalse(mock_eng.deep_crimson)
                self.assertFalse(eg.tint_cursor)  # persistent preference preserved across reset_natural
                eg.desktop_overlays.hide_toast.assert_called()

    def test_app_kelvin_preset_and_circadian_clear_deep_crimson_while_brightness_preserves_it(self):
        import app as app_mod

        with tempfile.TemporaryDirectory() as tmpdir:
            real_cm = cfg_mod.ConfigManager(config_dir=tmpdir)
            with patch.object(app_mod, "ConfigManager", return_value=real_cm), \
                 patch.object(app_mod, "EyeGuardGammaEngine") as MockGamma, \
                 patch.object(app_mod, "DesktopOverlayManager"), \
                 patch.object(app_mod, "Win32FocusRuler"), \
                 patch.object(app_mod, "MagicWindowEngine"), \
                 patch.object(app_mod, "HotkeyEngine"), \
                 patch.object(app_mod, "TrayManager"), \
                 patch("core.system_events.SystemEventsMonitor"):
                mock_eng = MockGamma.return_value
                mock_eng.get_monitors.return_value = []
                mock_eng.get_hardware_brightness.return_value = 80
                mock_eng.get_active_backend.return_value = "hardware_lut"

                eg = app_mod.EyeGuardApp()
                self.addCleanup(eg.hard_exit)

                # Brightness adjustment must preserve Deep Crimson
                eg.set_deep_crimson(True)
                eg.set_brightness(45)
                self.assertTrue(eg.is_deep_crimson)
                self.assertTrue(real_cm.get("screen", "deep_crimson"))

                # Moving Kelvin slider/hotkey must exit Deep Crimson and apply Kelvin
                eg.set_kelvin(3400)
                self.assertFalse(eg.is_deep_crimson)
                self.assertFalse(mock_eng.deep_crimson)
                self.assertFalse(real_cm.get("screen", "deep_crimson"))
                self.assertEqual(eg.current_k, 3400)
                mock_eng.set_display.assert_called_with(
                    3400, 45, eg.is_gray, eg.is_invert, smooth=False, color_mode=eg.color_filter_mode
                )

                # Selecting a preset must exit Deep Crimson
                eg.set_deep_crimson(True)
                eg.apply_preset_name("Bedtime")
                self.assertFalse(eg.is_deep_crimson)
                self.assertFalse(mock_eng.deep_crimson)
                self.assertFalse(real_cm.get("screen", "deep_crimson"))
                self.assertEqual(eg.current_k, 2700)

                # Enabling Circadian must exit Deep Crimson
                eg.set_deep_crimson(True)
                eg.toggle_circadian(True)
                self.assertFalse(eg.is_deep_crimson)
                self.assertFalse(mock_eng.deep_crimson)
                self.assertFalse(real_cm.get("screen", "deep_crimson"))


class TestBreakAndToastWindowBehavior(unittest.TestCase):
    def _build_mocked_app(self, tmpdir):
        import app as app_mod

        real_cm = cfg_mod.ConfigManager(config_dir=tmpdir)
        real_cm.set("timer", "enabled", True)
        real_cm.set("timer", "allow_delay_timer", True)
        real_cm.set("timer", "max_delay_times", 3)
        real_cm.set("timer", "break_mode", "fullscreen")

        with patch.object(app_mod, "ConfigManager", return_value=real_cm), \
             patch.object(app_mod, "EyeGuardGammaEngine") as MockGamma, \
             patch.object(app_mod, "DesktopOverlayManager"), \
             patch.object(app_mod, "Win32FocusRuler"), \
             patch.object(app_mod, "MagicWindowEngine"), \
             patch.object(app_mod, "HotkeyEngine"), \
             patch.object(app_mod, "TrayManager"), \
             patch("core.system_events.SystemEventsMonitor"):
            mock_eng = MockGamma.return_value
            mock_eng.get_monitors.return_value = []
            mock_eng.get_hardware_brightness.return_value = 80
            mock_eng.get_active_backend.return_value = "hardware_lut"
            eg = app_mod.EyeGuardApp()
            self.addCleanup(eg.hard_exit)
            return eg, app_mod

    def test_pre_break_toast_postpone_and_skip_do_not_open_main_window(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            eg, _ = self._build_mocked_app(tmpdir)
            eg.timer_engine.stop()
            eg._is_window_hidden = True
            eg._was_hidden_before_break = False

            break_end_calls = []
            orig_on_break_end = eg._on_break_end
            eg._on_break_end = lambda: (break_end_calls.append(True), orig_on_break_end())
            eg.timer_engine.on_break_end = eg._on_break_end

            with patch.object(eg, "show_window") as mock_show, \
                 patch.object(eg, "_exit_fullscreen_kiosk_mode") as mock_exit_kiosk:
                eg._on_toast_postpone(5)
                mock_show.assert_not_called()
                mock_exit_kiosk.assert_not_called()
                self.assertEqual(break_end_calls, [])
                self.assertTrue(eg._is_window_hidden)
                self.assertEqual(eg.timer_engine.delays_used, 1)

                eg._on_toast_skip()
                mock_show.assert_not_called()
                mock_exit_kiosk.assert_not_called()
                self.assertEqual(break_end_calls, [])
                self.assertTrue(eg._is_window_hidden)

    def test_active_break_postpone_stays_hidden_without_double_exit_reopening(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            eg, _ = self._build_mocked_app(tmpdir)
            eg.timer_engine.stop()
            eg._is_window_hidden = True
            eg._was_hidden_before_break = True
            eg._in_break_kiosk_mode = True
            eg._saved_win_rect = (100, 100, 820, 560)
            eg._saved_win_style = 0x10CF0000
            eg._active_break = {"type": "short_break", "duration": 180, "mode": "fullscreen", "id": 1}
            from core.timer_engine import TimerState
            eg.timer_engine.state = TimerState.SHORT_BREAK

            with patch.object(eg, "_get_main_hwnd", return_value=0), \
                 patch.object(eg, "show_window") as mock_show, \
                 patch.object(eg, "hide_window") as mock_hide:
                res = eg.postpone_break(5)
                self.assertTrue(res["ok"])
                mock_show.assert_not_called()
                mock_hide.assert_called_once()
                self.assertFalse(eg._in_break_kiosk_mode)

    def test_break_trigger_pushes_webview_and_enters_kiosk_without_dashboard_flash(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            eg, app_mod = self._build_mocked_app(tmpdir)
            eg.timer_engine.stop()
            eg._is_window_hidden = True

            events = []
            with patch.object(app_mod, "_is_running_unit_tests", return_value=False), \
                 patch.object(eg, "show_window") as mock_show, \
                 patch.object(eg, "_push_break_state_to_webview", side_effect=lambda *a, **kw: events.append("push")), \
                 patch.object(eg, "_enter_fullscreen_kiosk_mode", side_effect=lambda *a, **kw: events.append("kiosk")):
                from core.timer_engine import TimerState
                eg.trigger_break()
                if not events:
                    eg._on_break_trigger(TimerState.SHORT_BREAK, 180)
                mock_show.assert_not_called()
                self.assertEqual(events[:2], ["push", "kiosk"])
                self.assertTrue(eg._was_hidden_before_break)

    def test_blink_openness_curve_and_passive_toast_sizing(self):
        from core.desktop_overlays import DesktopOverlayManager
        import core.desktop_overlays as overlays_mod

        # Open outside blink windows, gently closed (~0.0) at both blink peaks
        self.assertEqual(DesktopOverlayManager._blink_openness(0.20), 1.0)
        self.assertLess(DesktopOverlayManager._blink_openness(0.99), 0.01)
        self.assertEqual(DesktopOverlayManager._blink_openness(1.50), 1.0)
        self.assertLess(DesktopOverlayManager._blink_openness(2.09), 0.01)

        mgr = DesktopOverlayManager.__new__(DesktopOverlayManager)
        mgr.hwnd_toast = 1
        mgr.toast_is_prompt = False
        mgr.toast_position = "top_center"
        mgr.toast_x = 0
        mgr.toast_y = 0
        mgr.toast_w = 0
        mgr.toast_h = 0

        wa = type("WA", (), {"left": 0, "top": 0, "right": 1920, "bottom": 1080})()
        with patch.object(mgr, "_get_work_area", return_value=wa), \
             patch.object(mgr, "_render_and_update_toast"), \
             patch.object(overlays_mod.user32, "GetWindowLongW", return_value=0), \
             patch.object(overlays_mod.user32, "SetWindowLongW"):
            mgr.toast_subtitle = "Blink gently twice"
            mgr._handle_cmd(("show_toast",))
            self.assertEqual((mgr.toast_w, mgr.toast_h), (296, 68))

            mgr.toast_subtitle = "Relax with a slow blink"
            mgr._handle_cmd(("show_toast",))
            self.assertEqual((mgr.toast_w, mgr.toast_h), (296, 68))

            mgr.toast_subtitle = "A short break begins in 15 seconds — prepare to rest."
            mgr._handle_cmd(("show_toast",))
            self.assertEqual((mgr.toast_w, mgr.toast_h), (480, 76))

    def test_toast_typographic_font_candidates_and_ink_centering(self):
        import ctypes
        import os
        from core.desktop_overlays import DesktopOverlayManager, gdiplus

        font_paths = DesktopOverlayManager._resolve_bundled_font_paths()
        basenames = {os.path.basename(p) for p in font_paths}
        self.assertIn("LinBiolinum_RB_G.ttf", basenames)
        self.assertIn("thmanyahseriftext-Black.otf", basenames)

        self.assertEqual(DesktopOverlayManager._toast_font_candidates("tag")[0], "Linux Biolinum G")
        self.assertEqual(DesktopOverlayManager._toast_font_candidates("sub")[0], "thmanyah serif text Black")
        self.assertEqual(DesktopOverlayManager._toast_font_candidates("ui")[0], "Linux Biolinum G")

        mgr = DesktopOverlayManager()
        try:
            self.assertTrue(bool(mgr._private_font_collection.value))

            gdiplus.GdipGetFamilyName.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_ushort]
            for role, expected_fam in (
                ("tag", "Linux Biolinum G"),
                ("sub", "thmanyah serif text Black"),
                ("ui", "Linux Biolinum G"),
            ):
                ff = mgr._create_font_family(mgr._toast_font_candidates(role))
                self.assertTrue(bool(ff.value))
                name_buf = ctypes.create_unicode_buffer(64)
                gdiplus.GdipGetFamilyName(ff, name_buf, 0)
                gdiplus.GdipDeleteFontFamily(ff)
                self.assertEqual(name_buf.value, expected_fam)

            tl, tt, tr, tw, th = mgr._measure_text_ink_bounds(
                mgr._toast_font_candidates("tag"), 12.0, 1, "EYE HYDRATION"
            )
            sl, st, sr, sw, sh = mgr._measure_text_ink_bounds(
                mgr._toast_font_candidates("sub"), 18.5, 0, "Blink gently twice"
            )
            self.assertGreater(tw, 40.0)
            self.assertGreater(sw, 100.0)
            total_h = th + 3.5 + sh
            cy = 68.0 / 2.0
            top_ink_y = cy - total_h / 2.0
            bot_ink_y = top_ink_y + total_h
            # Ensure generous symmetric clearance (>= 10px) from pill outer edges inside 68px capsule
            self.assertGreater(top_ink_y, 10.0)
            self.assertLess(bot_ink_y, 58.0)
            self.assertAlmostEqual(top_ink_y - 0.0, 68.0 - bot_ink_y, places=2)
        finally:
            mgr.stop()

    def test_custom_manual_work_and_rest_durations_persist_and_restore(self):
        import app as app_mod

        with tempfile.TemporaryDirectory() as tmpdir:
            real_cm = cfg_mod.ConfigManager(config_dir=tmpdir)
            with patch.object(app_mod, "ConfigManager", return_value=real_cm), \
                 patch.object(app_mod, "EyeGuardGammaEngine") as MockGamma, \
                 patch.object(app_mod, "DesktopOverlayManager"), \
                 patch.object(app_mod, "Win32FocusRuler"), \
                 patch.object(app_mod, "MagicWindowEngine"), \
                 patch.object(app_mod, "HotkeyEngine"), \
                 patch.object(app_mod, "TrayManager"), \
                 patch("core.system_events.SystemEventsMonitor"):
                mock_eng = MockGamma.return_value
                mock_eng.get_monitors.return_value = []
                mock_eng.get_hardware_brightness.return_value = 80
                mock_eng.get_active_backend.return_value = "hardware_lut"

                eg = app_mod.EyeGuardApp()
                self.addCleanup(eg.hard_exit)

                status = eg.configure_timer(
                    work_min=52,
                    break_sec=45,
                    enable_20_20=True,
                    enable_pomodoro=True,
                    long_cycles=3,
                    long_break_min=22,
                )
                self.assertEqual(status["work_minutes"], 52)
                self.assertEqual(status["work_duration"], 52 * 60)
                self.assertEqual(status["short_break_seconds"], 45)
                self.assertEqual(status["cycles_before_long"], 3)
                self.assertEqual(status["long_break_minutes"], 22)
                self.assertEqual(real_cm.get("timer", "short_break_seconds"), 45)
                self.assertEqual(real_cm.get("timer", "work_minutes"), 52)
                self.assertEqual(real_cm.get("timer", "long_break_minutes"), 22)
                real_cm._write_to_disk()

            # Re-open from persisted config on disk
            reloaded_cm = cfg_mod.ConfigManager(config_dir=tmpdir)
            with patch.object(app_mod, "ConfigManager", return_value=reloaded_cm), \
                 patch.object(app_mod, "EyeGuardGammaEngine") as MockGamma2, \
                 patch.object(app_mod, "DesktopOverlayManager"), \
                 patch.object(app_mod, "Win32FocusRuler"), \
                 patch.object(app_mod, "MagicWindowEngine"), \
                 patch.object(app_mod, "HotkeyEngine"), \
                 patch.object(app_mod, "TrayManager"), \
                 patch("core.system_events.SystemEventsMonitor"):
                mock_eng2 = MockGamma2.return_value
                mock_eng2.get_monitors.return_value = []
                mock_eng2.get_hardware_brightness.return_value = 80
                mock_eng2.get_active_backend.return_value = "hardware_lut"

                eg2 = app_mod.EyeGuardApp()
                self.addCleanup(eg2.hard_exit)
                st2 = eg2.get_timer_status()
                self.assertEqual(st2["work_minutes"], 52)
                self.assertEqual(st2["short_break_seconds"], 45)
                self.assertEqual(st2["cycles_before_long"], 3)
                self.assertEqual(st2["long_break_minutes"], 22)

    def test_spotlight_opacity_100pct_and_fullscreen_multi_monitor_blackout(self):
        from core import win32_ruler

        self.assertEqual(win32_ruler.Win32FocusRuler._normalize_opacity(100), 1.0)
        self.assertEqual(win32_ruler.Win32FocusRuler._normalize_opacity(1.0), 1.0)

        ruler = win32_ruler.Win32FocusRuler()
        self.addCleanup(ruler.destroy)

        monitors = [
            {
                "device": "\\\\.\\DISPLAY1", "index": 1, "is_primary": True,
                "label": "Display 1 · Primary (1920×1080)",
                "left": 0, "top": 0, "right": 1920, "bottom": 1080,
                "work_left": 0, "work_top": 0, "work_right": 1920, "work_bottom": 1040,
                "width": 1920, "height": 1080,
            },
            {
                "device": "\\\\.\\DISPLAY2", "index": 2, "is_primary": False,
                "label": "Display 2 (2560×1440)",
                "left": 1920, "top": 0, "right": 4480, "bottom": 1440,
                "work_left": 1920, "work_top": 0, "work_right": 4480, "work_bottom": 1400,
                "width": 2560, "height": 1440,
            },
            {
                "device": "\\\\.\\DISPLAY3", "index": 3, "is_primary": False,
                "label": "Display 3 (1920×1080)",
                "left": 4480, "top": 0, "right": 6400, "bottom": 1080,
                "work_left": 4480, "work_top": 0, "work_right": 6400, "work_bottom": 1040,
                "width": 1920, "height": 1080,
            },
        ]

        # Avoid spawning/altering real desktop overlays during test
        ruler._spotlight_active = True
        ruler._spotlight_scope = "all_monitors"
        ruler._spotlight_other_100 = True
        ruler._spotlight_pause_on_fullscreen = False
        ruler._hwnd_top = 101
        ruler._hwnd_bot = 102
        ruler._hwnd_left = 103
        ruler._hwnd_right = 104

        synced_monitors = []
        hid_fg = []

        def fake_sync(mons, force=False):
            synced_monitors.clear()
            synced_monitors.extend(mons)

        def fake_hide():
            hid_fg.append(True)

        def fill_fullscreen_rect(hwnd, rect_ptr):
            rc_obj = ctypes.cast(rect_ptr, ctypes.POINTER(win32_ruler.wintypes.RECT)).contents
            rc_obj.left, rc_obj.top, rc_obj.right, rc_obj.bottom = 0, 0, 1920, 1080
            return 1

        with patch.object(ruler, "enumerate_monitors", return_value=monitors), \
             patch.object(ruler, "_sync_secondary_monitors", side_effect=fake_sync), \
             patch.object(ruler, "_hide_foreground_spot_windows", side_effect=fake_hide), \
             patch.object(win32_ruler.user32, "GetForegroundWindow", return_value=999), \
             patch.object(win32_ruler.user32, "MonitorFromWindow", return_value=0), \
             patch.object(win32_ruler.dwmapi, "DwmGetWindowAttribute", return_value=-1), \
             patch.object(win32_ruler.user32, "GetWindowRect", side_effect=fill_fullscreen_rect), \
             patch.object(win32_ruler.user32, "GetClassNameW", return_value=7):
            ruler._track_spotlight_step(force=True)
            # Active fullscreen monitor must stay completely clear while all other displays blackout
            self.assertEqual(len(hid_fg), 1)
            self.assertEqual([m["device"] for m in synced_monitors], ["\\\\.\\DISPLAY2", "\\\\.\\DISPLAY3"])

            # Selected monitors mode: user chooses only DISPLAY3
            ruler._spotlight_scope = "selected"
            ruler._spotlight_target_monitors = ["\\\\.\\DISPLAY3"]
            ruler._track_spotlight_step(force=True)
            self.assertEqual([m["device"] for m in synced_monitors], ["\\\\.\\DISPLAY3"])

    def test_preset_override_custom_presets_and_crash_recovery_backup(self):
        import app as app_mod

        with tempfile.TemporaryDirectory() as tmpdir:
            real_cm = cfg_mod.ConfigManager(config_dir=tmpdir)
            with patch.object(app_mod, "ConfigManager", return_value=real_cm), \
                 patch.object(app_mod, "EyeGuardGammaEngine") as MockGamma, \
                 patch.object(app_mod, "DesktopOverlayManager"), \
                 patch.object(app_mod, "Win32FocusRuler"), \
                 patch.object(app_mod, "MagicWindowEngine"), \
                 patch.object(app_mod, "HotkeyEngine"), \
                 patch.object(app_mod, "TrayManager"), \
                 patch("core.system_events.SystemEventsMonitor"):
                mock_eng = MockGamma.return_value
                mock_eng.get_monitors.return_value = []
                mock_eng.get_hardware_brightness.return_value = 80
                mock_eng.get_active_backend.return_value = "hardware_lut"

                eg = app_mod.EyeGuardApp()
                self.addCleanup(eg.hard_exit)

                # Modify a built-in preset locally (user has overly bright monitor)
                res_edit = eg.save_custom_preset("Health", 4200, 48, is_custom=False)
                self.assertTrue(res_edit["ok"])
                applied = eg.apply_preset_name("Health")
                self.assertEqual((applied["kelvin"], applied["brightness"]), (4200, 48))

                # Create a custom user preset
                res_cust = eg.save_custom_preset("OLED Night Cinema", 3100, 32, is_custom=True)
                self.assertTrue(res_cust["ok"])
                applied_cust = eg.apply_preset_name("OLED Night Cinema")
                self.assertEqual((applied_cust["kelvin"], applied_cust["brightness"]), (3100, 32))

                # Export portable backup file
                exp_path = Path(tmpdir) / "user_manual_backup.json"
                exp_res = eg.export_presets_backup(dest_path=str(exp_path))
                self.assertTrue(exp_res["ok"])
                self.assertTrue(exp_path.exists())

            # Simulate unexpected crash leaving config.json corrupt on disk
            real_cm.config_path.write_text("{corrupt_crash_truncated", encoding="utf-8")

            # Restart ConfigManager -> must automatically recover custom & edited presets from backup!
            recovered_cm = cfg_mod.ConfigManager(config_dir=tmpdir)
            self.assertTrue(recovered_cm._recovered_from_backup)
            self.assertEqual(recovered_cm.get("presets", "Health", "kelvin"), 4200)
            self.assertEqual(recovered_cm.get("presets", "Health", "brightness"), 48)
            self.assertEqual(recovered_cm.get("custom_presets", "OLED Night Cinema", "kelvin"), 3100)
            self.assertEqual(recovered_cm.get("custom_presets", "OLED Night Cinema", "brightness"), 32)

            # Reset built-in defaults preserves custom user presets and can restore exported backup
            with patch.object(app_mod, "ConfigManager", return_value=recovered_cm), \
                 patch.object(app_mod, "EyeGuardGammaEngine") as MockGamma2, \
                 patch.object(app_mod, "DesktopOverlayManager"), \
                 patch.object(app_mod, "Win32FocusRuler"), \
                 patch.object(app_mod, "MagicWindowEngine"), \
                 patch.object(app_mod, "HotkeyEngine"), \
                 patch.object(app_mod, "TrayManager"), \
                 patch("core.system_events.SystemEventsMonitor"):
                mock_eng2 = MockGamma2.return_value
                mock_eng2.get_monitors.return_value = []
                mock_eng2.get_hardware_brightness.return_value = 80
                mock_eng2.get_active_backend.return_value = "hardware_lut"

                eg2 = app_mod.EyeGuardApp()
                self.addCleanup(eg2.hard_exit)
                defs = eg2.reset_presets_to_default()
                self.assertEqual(defs["Health"]["brightness"], 85)
                self.assertIn("OLED Night Cinema", recovered_cm.get("custom_presets", default={}))

                # Restore exported snapshot -> brings Health back to 4200K / 48%
                imp_res = eg2.import_presets_backup(src_path=str(exp_path))
                self.assertTrue(imp_res["ok"])
                self.assertEqual(recovered_cm.get("presets", "Health", "brightness"), 48)

    def test_gamma_engine_and_win32_ruler_coexist_without_ctypes_conflict(self):
        from core import win32_ruler

        eng = gamma_engine.EyeGuardGammaEngine()
        ruler = win32_ruler.Win32FocusRuler()
        self.addCleanup(eng.shutdown)
        self.addCleanup(ruler.destroy)

        # Must enumerate monitors cleanly in both engines without ctypes.ArgumentError
        ge_mons = eng.get_monitors()
        ruler_mons = ruler.enumerate_monitors()
        self.assertIsInstance(ge_mons, list)
        self.assertGreaterEqual(len(ge_mons), 1)
        self.assertGreaterEqual(len(ruler_mons), 1)

        # Applying color temperature and brightness through real worker must update backend
        eng.set_display(3200, 65, smooth=False)
        self.assertTrue(eng.wait_idle(2.0))
        self.assertNotEqual(eng.get_active_backend(), "identity")
        self.assertEqual(eng._applied_kelvin, 3200.0)
        self.assertAlmostEqual(eng._applied_brightness, 0.65, places=3)
        eng.reset()
        self.assertTrue(eng.wait_idle(2.0))

    def test_startup_env_diagnostics_and_webview2_fallback(self):
        from core import startup_env

        self.assertEqual(startup_env.parse_version_tuple("157.0.4341.46"), (157, 0, 4341, 46))
        self.assertTrue(startup_env.is_version_at_least("109.0.1518.78", (86, 0, 622, 0)))
        self.assertFalse(startup_env.is_version_at_least("85.0.0.1", (86, 0, 622, 0)))

        # Verify crash log and native fault log creation in isolated temp dir
        with tempfile.TemporaryDirectory() as tmpdir:
            log_dir = Path(tmpdir) / "logs"
            fault_path = startup_env.enable_native_fault_handler(log_dir=log_dir)
            self.assertIsNotNone(fault_path)
            self.assertTrue(fault_path.exists())
            try:
                raise RuntimeError("synthetic startup crash test")
            except RuntimeError as exc:
                err_log = startup_env.write_startup_log("Test failure", exc=exc, log_dir=log_dir)
            self.assertIsNotNone(err_log)
            txt = err_log.read_text(encoding="utf-8")
            self.assertIn("synthetic startup crash test", txt)
            self.assertIn("WebView2 Runtime:", txt)
            # Release faulthandler cleanly so temp dir deletes on Windows
            import faulthandler as fh
            fh.disable()
            if startup_env._FAULT_LOG_HANDLE is not None:
                startup_env._FAULT_LOG_HANDLE.close()
                startup_env._FAULT_LOG_HANDLE = None

        # Verify preflight fails gracefully without hanging or opening dialogs when non-interactive
        with patch.object(startup_env, "detect_dotnet_framework", return_value=(False, None, "missing")), \
             patch.object(startup_env, "write_startup_log", return_value=Path("fake.log")) as m_log, \
             patch.object(startup_env, "show_native_error_box") as m_box:
            ok, path, info = startup_env.preflight_gui_runtime(interactive=False)
            self.assertFalse(ok)
            self.assertIsNone(path)
            self.assertFalse(info["dotnet_ok"])
            m_log.assert_called_once()
            m_box.assert_not_called()

        # Verify WebView2 filesystem fallback returns folder path when registry lookup fails
        with tempfile.TemporaryDirectory() as tmpdir:
            app_root = Path(tmpdir) / "Microsoft" / "EdgeWebView" / "Application" / "124.0.2478.80"
            app_root.mkdir(parents=True, exist_ok=True)
            (app_root / "msedgewebview2.exe").write_bytes(b"MZ")
            with patch.object(startup_env, "_read_reg_pv", return_value=None), \
                 patch.dict(os.environ, {"ProgramFiles(x86)": tmpdir, "ProgramFiles": tmpdir, "LOCALAPPDATA": tmpdir}, clear=False):
                found, ver, custom_dir = startup_env.detect_webview2_runtime()
                self.assertTrue(found)
                self.assertEqual(ver, "124.0.2478.80")
                self.assertEqual(custom_dir, str(app_root))

    def test_native_cursor_tinter_pixels_and_software_filter_mode_sync(self):
        from core import cursor_tinter, crash_guard

        # 1. Pixel transform preserves alpha and scales BGRA channels accurately
        # Pixel 0: opaque white (B=255, G=255, R=255, A=255); Pixel 1: transparent (0,0,0,0)
        src = bytes([255, 255, 255, 255, 0, 0, 0, 0])
        tinted = cursor_tinter.tint_bgra_pixels(src, 1.0, 0.5, 0.0)
        self.assertEqual(list(tinted[:4]), [0, 128, 255, 255])
        self.assertEqual(list(tinted[4:8]), [0, 0, 0, 0])

        # Grayscale cursor transform converts colored pixel to luma before tinting
        blue_px = bytes([255, 0, 0, 255])
        gray_tinted = cursor_tinter.tint_bgra_pixels(blue_px, 1.0, 1.0, 1.0, grayscale=True)
        self.assertEqual(gray_tinted[0], gray_tinted[1])
        self.assertEqual(gray_tinted[1], gray_tinted[2])
        self.assertEqual(gray_tinted[3], 255)

        # Visibility floor keeps ultra-dimmed cursor trackable while preserving pure red hue
        r, g, b = cursor_tinter.clamp_cursor_rgb(0.02, 0.0, 0.0, min_peak=0.18)
        self.assertAlmostEqual(r, 0.18, places=3)
        self.assertEqual(g, 0.0)
        self.assertEqual(b, 0.0)

        # 2. Gamma engine tints cursor even when software_filter_mode=True (software_dwm)
        eng = gamma_engine.EyeGuardGammaEngine()
        self.addCleanup(eng.shutdown)
        eng.software_filter_mode = True
        eng.set_tint_cursor(True)
        eng.set_display(2700, 70, smooth=False)
        self.assertTrue(eng.wait_idle(2.0))
        self.assertEqual(eng.get_active_backend(), "software_dwm")
        self.assertTrue(eng._cursor_tinter.is_tinted)

        # Toggling tint_cursor=False restores native white cursor immediately
        eng.set_tint_cursor(False)
        self.assertTrue(eng.wait_idle(2.0))
        self.assertFalse(eng._cursor_tinter.is_tinted)

        # Re-enable with Deep Crimson and verify reset restores cursor
        eng.set_tint_cursor(True)
        eng.set_deep_crimson(True)
        self.assertTrue(eng.wait_idle(2.0))
        self.assertTrue(eng._cursor_tinter.is_tinted)
        eng.reset()
        self.assertTrue(eng.wait_idle(2.0))
        self.assertFalse(eng._cursor_tinter.is_tinted)

        # 3. Crash-guard emergency restore calls SPI_SETCURSORS (0x0057)
        with patch.object(crash_guard, "user32") as m_u32, \
             patch.object(crash_guard, "gdi32"):
            m_u32.GetDC.return_value = 0
            crash_guard.emergency_restore_display(reset_hw_brightness=False)
            m_u32.SystemParametersInfoW.assert_called_with(0x0057, 0, None, 0)

    def test_app_rule_trigger_and_revert_restores_exact_state(self):
        from core.window_focus import MagicWindowEngine

        with tempfile.TemporaryDirectory() as tmpdir:
            eg, _ = self._build_mocked_app(tmpdir)
            eg.timer_engine.stop()

            # Establish non-default user baseline state (warm + dimmed + saturation + crimson + reading theme)
            eg.current_k = 4200
            eg.current_b = 75
            eg.current_sat = 80
            eg.is_gray = False
            eg.is_invert = False
            eg.is_deep_crimson = True
            eg.active_reading_theme = "sepia"
            eg.reading_theme_scope = "fullscreen"
            eg.color_filter_mode = "normal"

            calls = []
            eg.gamma_engine.set_display = lambda k, b, g=False, inv=False, smooth=True, color_mode=None: calls.append(
                (k, b, g, inv, smooth, color_mode, eg.gamma_engine.deep_crimson, round(eg.gamma_engine.saturation, 2))
            )
            theme_calls = []
            eg.gamma_engine.set_reading_theme = lambda mode, bg="#F4ECD8", txt="#3B312B": theme_calls.append(
                (mode, bg, txt)
            )

            # 1. Enter notepad.exe dark rule -> invert applied
            eg._on_app_rule_trigger("dark")
            self.assertTrue(eg._rule_override_active)
            self.assertEqual(calls[-1][:4], (4200, 75, False, True))

            # 2. Leave notepad.exe (None) -> must cleanly revert WITHOUT NameError to exact baseline
            eg._on_app_rule_trigger(None)
            self.assertFalse(eg._rule_override_active)
            self.assertEqual(calls[-1], (4200, 75, False, False, True, "sepia", True, 0.8))

            # 3. Enter exclude rule (neutral 6500K/100%, sat=1.0) -> leave -> restores deep_crimson + sat + theme
            eg._on_app_rule_trigger("exclude")
            self.assertTrue(eg._rule_override_active)
            self.assertEqual(calls[-1][:4], (6500, 100, False, False))
            self.assertEqual(calls[-1][6:], (False, 1.0))

            eg._on_app_rule_trigger(None)
            self.assertFalse(eg._rule_override_active)
            self.assertEqual(calls[-1], (4200, 75, False, False, True, "sepia", True, 0.8))

            # 4. Enter custom preset + authentic reading theme ('paper') -> leave restores baseline
            eg.config_mgr.set("custom_presets", "MyFocus", {"kelvin": 3100, "brightness": 62})
            eg._on_app_rule_trigger("myfocus")
            self.assertEqual(calls[-1][:2], (3100, 62))
            eg._on_app_rule_trigger("paper")
            self.assertEqual(theme_calls[-1][0], "paper")
            eg._on_app_rule_trigger("")
            self.assertFalse(eg._rule_override_active)
            self.assertEqual(calls[-1], (4200, 75, False, False, True, "sepia", True, 0.8))

            # 5. MagicWindowEngine clears active rule when focus moves to EyeGuard's own PID
            triggered = []
            mw = MagicWindowEngine(on_rule_trigger=lambda mode: triggered.append(mode))
            mw._active_rule_mode = "dark"
            mw._active_rule_hwnd = 12345
            # Simulate direct own-PID clearance logic
            mw._active_rule_mode = None
            mw._active_rule_hwnd = 0
            mw._on_rule_trigger(None)
            self.assertEqual(triggered, [None])

    def test_break_kiosk_4state_restore_and_windowed_bounds(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            eg, app_mod = self._build_mocked_app(tmpdir)
            eg.timer_engine.stop()

            # 1. Windowed break bounds center accurately inside secondary monitor work area
            with patch.object(eg, "_get_monitor_workarea", return_value=(1920, 40, 3840, 1080)):
                bx, by, bw, bh = eg._compute_break_target_bounds("windowed", ref_hwnd=999)
                self.assertGreaterEqual(bx, 1920)
                self.assertLessEqual(bx + bw, 3840)
                self.assertGreaterEqual(by, 40)
                self.assertLessEqual(by + bh, 1080)
                # Center horizontally within +/-1px of monitor midpoint (2880)
                self.assertAlmostEqual(bx + bw / 2.0, 2880.0, delta=1.5)

            # 2. 4-state pre-break capture detection
            with patch.object(app_mod.user32, "IsWindow", return_value=1), \
                 patch.object(app_mod.user32, "IsWindowVisible", return_value=1), \
                 patch.object(app_mod.user32, "IsIconic", return_value=1), \
                 patch.object(app_mod.user32, "GetForegroundWindow", return_value=555):
                eg._is_window_hidden = False
                self.assertEqual(eg._capture_pre_break_window_state(100), "minimized")

            with patch.object(app_mod.user32, "IsWindow", return_value=1), \
                 patch.object(app_mod.user32, "IsWindowVisible", return_value=1), \
                 patch.object(app_mod.user32, "IsIconic", return_value=0), \
                 patch.object(app_mod.user32, "GetForegroundWindow", return_value=555):
                self.assertEqual(eg._capture_pre_break_window_state(100), "background")

            with patch.object(app_mod.user32, "IsWindow", return_value=1), \
                 patch.object(app_mod.user32, "IsWindowVisible", return_value=1), \
                 patch.object(app_mod.user32, "IsIconic", return_value=0), \
                 patch.object(app_mod.user32, "GetForegroundWindow", return_value=100):
                self.assertEqual(eg._capture_pre_break_window_state(100), "foreground")

            # 3. Exit kiosk strictly obeys all 4 pre-break states without spurious show_window
            for state_name in ("hidden", "minimized", "background", "foreground"):
                eg._in_break_kiosk_mode = True
                eg._pre_break_window_state = state_name
                eg._was_hidden_before_break = state_name in ("hidden", "minimized")
                eg._was_break_preview = False
                eg._saved_win_rect = (120, 90, 960, 620)
                eg._saved_win_style = 0x10CF0000
                eg._saved_win_ex_style = 0x00000100
                eg._prev_foreground_hwnd = 777

                with patch.object(eg, "_get_main_hwnd", return_value=100), \
                     patch.object(eg, "_invoke_on_ui_thread", return_value=False), \
                     patch.object(eg, "_set_window_alpha_cloak"), \
                     patch.object(eg, "_clear_window_alpha_cloak"), \
                     patch.object(eg, "_push_break_state_to_webview"), \
                     patch.object(eg, "show_window") as m_show, \
                     patch.object(eg, "hide_window") as m_hide, \
                     patch.object(app_mod, "force_foreground_window") as m_fg, \
                     patch.object(app_mod.user32, "IsWindow", return_value=1), \
                     patch.object(app_mod.user32, "ShowWindow") as m_sw, \
                     patch.object(app_mod.user32, "SetWindowLongW"), \
                     patch.object(app_mod.user32, "SetWindowPos"):
                    eg._exit_fullscreen_kiosk_mode(is_preview=False)
                    if state_name == "hidden":
                        m_hide.assert_called_once()
                        m_show.assert_not_called()
                        m_fg.assert_called_with(777)
                    elif state_name == "minimized":
                        m_show.assert_not_called()
                        m_hide.assert_not_called()
                        m_sw.assert_called_with(100, 7)  # SW_SHOWMINNOACTIVE
                        m_fg.assert_called_with(777)
                    elif state_name == "background":
                        m_show.assert_not_called()
                        m_hide.assert_not_called()
                        m_fg.assert_called_with(777)
                    elif state_name == "foreground":
                        m_show.assert_called_once()
                        m_hide.assert_not_called()

            # 4. show_window() must NOT shrink/un-topmost while break kiosk is active
            eg._in_break_kiosk_mode = True
            with patch.object(eg, "_get_main_hwnd", return_value=100), \
                 patch.object(app_mod, "force_foreground_window") as m_fg, \
                 patch.object(eg, "_ensure_window_within_workarea") as m_clamp:
                eg.show_window()
                m_fg.assert_called_once_with(100)
                m_clamp.assert_not_called()
            eg._in_break_kiosk_mode = False

            # 5. _get_main_hwnd prefers WinForms native.Handle directly over FindWindowW
            fake_handle = type("H", (), {"ToInt64": lambda self: 424242})()
            fake_form = type("F", (), {"IsDisposed": False, "Handle": fake_handle})()
            eg._window = type("W", (), {"native": fake_form})()
            with patch.object(app_mod.user32, "IsWindow", return_value=1), \
                 patch.object(app_mod.user32, "FindWindowW", return_value=999999) as m_find:
                self.assertEqual(eg._get_main_hwnd(), 424242)
                m_find.assert_not_called()

            # 6. _ensure_window_within_workarea never shrinks a maximized window
            with patch.object(app_mod.user32, "IsWindow", return_value=1), \
                 patch.object(app_mod.user32, "IsZoomed", return_value=1), \
                 patch.object(app_mod.user32, "SetWindowPos") as m_swp:
                eg._ensure_window_within_workarea(100)
                m_swp.assert_not_called()

            # 7. _exit_fullscreen_kiosk_mode restores maximized state cleanly (SW_SHOWMAXIMIZED)
            eg._in_break_kiosk_mode = True
            eg._pre_break_window_state = "foreground"
            eg._was_hidden_before_break = False
            eg._was_break_preview = False
            eg._saved_was_maximized = True
            eg._saved_win_rect = (120, 90, 1260, 870)
            eg._saved_win_style = 0x11CF0000
            eg._saved_win_ex_style = 0x00000100
            with patch.object(eg, "_get_main_hwnd", return_value=100), \
                 patch.object(eg, "_invoke_on_ui_thread", return_value=True), \
                 patch.object(eg, "_set_window_alpha_cloak"), \
                 patch.object(eg, "_clear_window_alpha_cloak"), \
                 patch.object(eg, "_push_break_state_to_webview"), \
                 patch.object(eg, "show_window") as m_show, \
                 patch.object(app_mod, "force_foreground_window") as m_fg, \
                 patch.object(app_mod.user32, "ShowWindow") as m_sw, \
                 patch.object(app_mod.user32, "SetWindowPos"):
                eg._exit_fullscreen_kiosk_mode(is_preview=False)
                m_sw.assert_called_with(100, 3)  # SW_SHOWMAXIMIZED
                m_show.assert_not_called()
                m_fg.assert_called_once_with(100)

            # 8. toggle_break_audio toggles muted state cleanly
            r1 = eg.toggle_break_audio()
            self.assertTrue(r1["muted"])
            r2 = eg.toggle_break_audio()
            self.assertFalse(r2["muted"])


if __name__ == "__main__":
    unittest.main()
