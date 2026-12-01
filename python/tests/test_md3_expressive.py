"""M3 Expressive 设计令牌消费层测试（文档 2）。"""

from __future__ import annotations

import os
import sys

try:
    import Vapor  # noqa: F401
except ImportError:
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from Vapor.theme.dynamic_color import seed_to_scheme, system_seed  # noqa: E402
from Vapor.theme.tokens import (  # noqa: E402
    ADD_ON_ROLES,
    get_shape,
    shape_for,
    type_for,
)
from Vapor.ui.motion import (  # noqa: E402
    EMPHASIZED_SPRING,
    HERO_SPRING,
    SPATIAL_SPRING,
    spring,
)
from Vapor.vos_base.shape_morph import (  # noqa: E402
    BUTTON,
    CARD,
    CHIP,
    FAB,
    MorphSpec,
    morph_radius,
)


def test_shape_for_components():
    # button=full：给最短边取一半；不给时退回超大圆角兜底。
    assert shape_for("button", "rest", 40) == 20
    assert shape_for("button") == float(get_shape("extraExtraLarge"))
    # 数字与 token 名两种形态
    assert shape_for("chip") == 8
    assert shape_for("dialog") == 28
    assert shape_for("fab") == float(get_shape("large"))
    # 未知组件走 medium 兜底，不抛异常
    assert shape_for("not-a-component") == float(get_shape("medium"))


def test_shape_for_card_states():
    assert shape_for("card", "rest") == float(get_shape("medium"))
    assert shape_for("card", "pressed") == float(get_shape("largeIncreased"))
    assert shape_for("card", "selected") == float(get_shape("largeIncreased"))


def test_type_for_language_and_emphasis():
    zh = type_for("bodyMedium")
    en = type_for("bodyMedium", lang="en")
    assert zh["lineHeight"] == round(zh["lineHeight"]) and zh["lineHeight"] == round(20 * 1.07)
    assert en["lineHeight"] == 20
    # emphasized 用更重字重，不依赖可变字体
    assert type_for("bodyMedium", emphasized=True)["fontWeight"] > type_for("bodyMedium")["fontWeight"]
    assert type_for("labelLarge", emphasized=True)["fontWeight"] == 700


def test_morph_presets_order_and_radius():
    assert BUTTON == MorphSpec("large", "extraLarge")
    assert CARD == MorphSpec("medium", "largeIncreased")
    assert FAB == MorphSpec("large", "extraExtraLarge")
    assert CHIP == MorphSpec("small", "medium")
    # rest 为 0 进度，active 为 1 进度；顺序不能反。
    assert morph_radius(BUTTON, 100, 0.0) == float(get_shape("large"))
    assert morph_radius(BUTTON, 100, 1.0) == float(get_shape("extraLarge"))


def test_motion_aliases_valid():
    for alias in (EMPHASIZED_SPRING, SPATIAL_SPRING, HERO_SPRING):
        assert len(alias) == 3
        assert alias[2] in ("spatial", "effects")
        v = spring(*alias)(0.5)
        assert 0.0 <= v <= 1.5


def test_fixed_accents_generated():
    light = seed_to_scheme(0xFF6750A4, dark=False)
    dark = seed_to_scheme(0xFF6750A4, dark=True)
    for role in ADD_ON_ROLES["fixed_accents"]:
        assert role in light.colors, role
        assert role in dark.colors, role
        # fixed 角色跨明暗保持一致
        assert light.colors[role] == dark.colors[role], role
    # on*Fixed 与对应容器应明显不同（对比度达标的基础）
    assert light.colors["onPrimaryFixed"] != light.colors["primaryFixed"]


def test_system_seed_hook(monkeypatch):
    monkeypatch.delenv("VAPOR_SYSTEM_SEED", raising=False)
    assert system_seed(0xFF112233) == 0xFF112233
    monkeypatch.setenv("VAPOR_SYSTEM_SEED", "FF445566")
    assert system_seed() == 0xFF445566
