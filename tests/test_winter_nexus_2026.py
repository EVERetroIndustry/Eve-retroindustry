"""SDE 3754864 - 3813659 (2026-11-27 to 12-10) reaches the calculator.

Two patches matter for industry:
  * 2026-12-01: the Empire Synchronizer rigs (Imperial Navy, Caldari Navy,
    Republic Fleet) need ~33% less Ancient Salvage. Pirate Synchronizers take
    the Empire ones as a component, so they get cheaper too.
  * 2026-12-08, Winter Nexus: Cryonic modules and Cryonic Synchronizer rigs,
    True Sansha modules and Kattar's officer items, all with blueprint copies
    from the Nexus FreeNET LP store.
"""
from __future__ import annotations

import os
import sqlite3

import pytest

from app.web.industry_helper import rig_applies_to_product

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EQUIPMENT_ME_RIG = 43920          # Standup M-Set Equipment Manufacturing ME I

# Ancient Salvage per blueprint, from the 2026-12-01 patch notes (small, medium, large)
SALVAGE = {
    30254: (100, 500, 2500),      # Electromechanical Hull Sheeting   (was 150/750/3750)
    30021: (100, 500, 2500),      # Modified Fluid Router             (was 150/750/3750)
    30024: (60, 300, 1500),       # Cartesian Temporal Coordinator    (was 90/450/2250)
    30019: (60, 300, 1500),       # Powdered C-540 Graphite           (was 90/450/2250)
    30252: (20, 100, 500),        # Thermoelectric Catalysts          (was 30/150/750)
}
EMPIRE_BLUEPRINTS = {             # (small, medium, large)
    "Imperial Navy": (96146, 96147, 96148),
    "Caldari Navy": (96149, 96150, 96151),
    "Republic Fleet": (96155, 96156, 96157),
}


def _sde():
    return sqlite3.connect(os.path.join(REPO, "sde_base.db"))


def _qty(conn, bp, mat):
    row = conn.execute("SELECT quantity FROM sde_blueprint_materials WHERE blueprint_type_id=?"
                       " AND activity='manufacturing' AND material_type_id=?", (bp, mat)).fetchone()
    return row[0] if row else None


@pytest.mark.parametrize("faction", sorted(EMPIRE_BLUEPRINTS))
def test_empire_synchronizers_need_a_third_less_ancient_salvage(faction):
    conn = _sde()
    for size, bp in enumerate(EMPIRE_BLUEPRINTS[faction]):
        got = {mat: _qty(conn, bp, mat) for mat in SALVAGE}
        assert got == {mat: q[size] for mat, q in SALVAGE.items()}, (faction, size)


def test_pirate_synchronizers_are_still_built_from_empire_ones():
    """Their saving comes through the component, so that link must hold."""
    conn = _sde()
    assert _qty(conn, 96774, 96130) == 1      # Small Dark Blood <- Small Imperial Navy
    assert _qty(conn, 96774, 96136) == 1      # Small Dark Blood <- Small Republic Fleet


@pytest.mark.parametrize("bp, product, name", [
    (98749, 98723, "Medium Cryonic Synchronizer"),
    (98752, 98726, "Kattar's Modified Large Cryonic Synchronizer"),
    (98753, 98707, "Cryonic Thermal Shield Hardener"),
    (98768, 98722, "Cryonic 100MN Afterburner"),
    (99053, 98828, "True Sansha Large Shield Extender"),
    (99057, 98823, "True Sansha Multispectrum Shield Hardener"),
    (99058, 98831, "Kattar’s Modified Tracking Disruptor"),
])
def test_winter_nexus_items_are_buildable(bp, product, name):
    conn = _sde()
    assert conn.execute("SELECT product_type_id FROM sde_blueprint_products"
                        " WHERE blueprint_type_id=? AND activity='manufacturing'",
                        (bp,)).fetchone()[0] == product
    assert conn.execute("SELECT name FROM sde_types WHERE type_id=?",
                        (product,)).fetchone()[0] == name
    assert conn.execute("SELECT COUNT(*) FROM sde_blueprint_materials WHERE blueprint_type_id=?"
                        " AND activity='manufacturing'", (bp,)).fetchone()[0] > 0


@pytest.mark.parametrize("product", [98723, 98707, 98722, 98828, 98831])
def test_equipment_rigs_bonus_the_new_modules_and_rigs(product):
    assert rig_applies_to_product(_sde(), EQUIPMENT_ME_RIG, product)


def test_skins_given_a_market_group_are_tradeable():
    """Halcyon Dawn (12-07), Akoman Sanguinary Savant and Avalanche Mabebu (12-01)."""
    ids = (63402, 63458, 63513, 63583, 98268, 99273)
    rows = _sde().execute(
        f"SELECT COUNT(*) FROM sde_types WHERE type_id IN ({','.join('?' * len(ids))})"
        " AND published=1 AND market_group_id IS NOT NULL", ids).fetchone()[0]
    assert rows == len(ids)


def test_last_years_winter_items_left_the_market():
    conn = _sde()
    name, published, market = conn.execute(
        "SELECT name, published, market_group_id FROM sde_types WHERE type_id=90697").fetchone()
    assert name.startswith("Expired ") and not published and market is None
