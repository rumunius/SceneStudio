"""LIBERO arena, asset, and region catalog for Scene Studio."""
from __future__ import annotations

ARENAS = [
    {
        "id": "tabletop",
        "problem": "LIBERO_Tabletop_Manipulation",
        "workspace_name": "main_table",
        "workspace_type": "table",
        "label": "标准桌面 (Tabletop)",
        "table_offset": [0.0, 0.0, 0.90],
        "table_bounds": [-0.45, 0.35, -0.45, 0.45],
        "default_suite": "libero_spatial",
        "default_task_id": 2,
    },
    {
        "id": "kitchen",
        "problem": "LIBERO_Kitchen_Tabletop_Manipulation",
        "workspace_name": "kitchen_table",
        "workspace_type": "kitchen_table",
        "label": "厨房台面 (Kitchen)",
        "table_offset": [0.0, 0.0, 0.90],
        "table_bounds": [-0.45, 0.35, -0.45, 0.45],
        "default_suite": "libero_spatial",
        "default_task_id": 2,
    },
    {
        "id": "living_room",
        "problem": "LIBERO_Living_Room_Tabletop_Manipulation",
        "workspace_name": "living_room_table",
        "workspace_type": "living_room_table",
        "label": "客厅桌 (Living Room)",
        "table_offset": [0.0, 0.0, 0.41],
        "table_bounds": [-0.40, 0.30, -0.40, 0.40],
        "default_suite": "libero_10",
        "default_task_id": 0,
    },
    {
        "id": "coffee_table",
        "problem": "LIBERO_Coffee_Table_Manipulation",
        "workspace_name": "coffee_table",
        "workspace_type": "coffee_table",
        "label": "茶几 (Coffee Table)",
        "table_offset": [0.0, 0.0, 0.41],
        "table_bounds": [-0.35, 0.30, -0.35, 0.35],
        "default_suite": "libero_10",
        "default_task_id": 0,
    },
    {
        "id": "study",
        "problem": "LIBERO_Study_Tabletop_Manipulation",
        "workspace_name": "study_table",
        "workspace_type": "study_table",
        "label": "书桌 (Study)",
        "table_offset": [-0.2, 0.0, 0.867],
        "table_bounds": [-0.35, 0.35, -0.40, 0.40],
        "default_suite": "libero_spatial",
        "default_task_id": 2,
    },
    {
        "id": "floor",
        "problem": "LIBERO_Floor_Manipulation",
        "workspace_name": "floor",
        "workspace_type": "floor",
        "label": "地板 (Floor)",
        "table_offset": [0.0, 0.0, 0.0],
        "table_bounds": [-0.40, 0.35, -0.40, 0.40],
        "default_suite": "libero_object",
        "default_task_id": 0,
    },
]

ARENA_BY_ID = {a["id"]: a for a in ARENAS}
ARENA_BY_PROBLEM = {a["problem"].lower(): a for a in ARENAS}

# Sub-regions exposed by containers/furniture in LIBERO BDDL.
ASSET_REGIONS = {
    "basket": ["contain_region"],
    "wooden_tray": ["contain_region"],
    "bowl_drainer": ["left_region", "right_region"],
    "desk_caddy": [
        "front_contain_region",
        "back_contain_region",
        "left_contain_region",
        "right_contain_region",
    ],
    "flat_stove": ["cook_region"],
    "microwave": ["heating_region", "top_side"],
    "wooden_cabinet": ["top_region", "middle_region", "bottom_region", "top_side"],
    "white_cabinet": ["top_region", "middle_region", "bottom_region", "top_side"],
    "wine_rack": ["top_region"],
    "wooden_two_layer_shelf": ["top_region", "bottom_region", "top_side"],
}

# Assets declared under (:fixtures ...) instead of (:objects ...) in LIBERO BDDL.
FIXTURE_TYPES = {
    "wooden_cabinet",
    "white_cabinet",
    "flat_stove",
    "microwave",
    "wine_rack",
    "wooden_two_layer_shelf",
    "desk_caddy",
    "short_cabinet",
    "short_fridge",
    "slide_cabinet",
    "wooden_shelf",
    "basin_faucet",
    "faucet",
    "window",
}

ASSET_CATALOG = [
    # Furniture / Articulated fixtures
    {"type": "wooden_cabinet", "label": "木质三层抽屉柜", "category": "furniture", "kind": "fixture", "default_yaw": 2.7},
    {"type": "white_cabinet", "label": "白色三层抽屉柜", "category": "furniture", "kind": "fixture", "default_yaw": 2.7},
    {"type": "microwave", "label": "微波炉 (可开门)", "category": "furniture", "kind": "fixture", "default_yaw": 0.0},
    {"type": "flat_stove", "label": "电磁炉/炉灶", "category": "furniture", "kind": "fixture", "default_yaw": 0.0},
    {"type": "wooden_two_layer_shelf", "label": "双层木架", "category": "furniture", "kind": "fixture", "default_yaw": 0.0},
    {"type": "wine_rack", "label": "红酒架", "category": "furniture", "kind": "fixture", "default_yaw": 0.0},
    {"type": "desk_caddy", "label": "桌面四格收纳盒", "category": "furniture", "kind": "fixture", "default_yaw": 0.0},
    {"type": "short_cabinet", "label": "矮柜", "category": "furniture", "kind": "fixture", "default_yaw": 0.0},
    {"type": "wooden_shelf", "label": "单层木架", "category": "furniture", "kind": "fixture", "default_yaw": 0.0},
    # Containers / Surfaces
    {"type": "plate", "label": "盘子", "category": "container", "kind": "object", "default_yaw": 0.0},
    {"type": "basket", "label": "收纳篮", "category": "container", "kind": "object", "default_yaw": 0.0},
    {"type": "wooden_tray", "label": "木质托盘", "category": "container", "kind": "object", "default_yaw": 0.0},
    {"type": "akita_black_bowl", "label": "黑碗", "category": "container", "kind": "object", "default_yaw": 0.0},
    {"type": "white_bowl", "label": "白碗", "category": "container", "kind": "object", "default_yaw": 0.0},
    {"type": "glazed_rim_porcelain_ramekin", "label": "小瓷盅 (Ramekin)", "category": "container", "kind": "object", "default_yaw": 0.0},
    {"type": "chefmate_8_frypan", "label": "平底煎锅", "category": "container", "kind": "object", "default_yaw": 0.0},
    {"type": "bowl_drainer", "label": "沥碗架", "category": "container", "kind": "object", "default_yaw": 0.0},
    {"type": "white_storage_box", "label": "白色收纳箱", "category": "container", "kind": "object", "default_yaw": 0.0},
    # Food / Grocery / Bottles
    {"type": "alphabet_soup", "label": "字母汤罐头", "category": "food", "kind": "object", "default_yaw": 0.0},
    {"type": "tomato_sauce", "label": "番茄酱罐头", "category": "food", "kind": "object", "default_yaw": 0.0},
    {"type": "ketchup", "label": "番茄沙司瓶", "category": "food", "kind": "object", "default_yaw": 0.0},
    {"type": "bbq_sauce", "label": "烧烤酱瓶", "category": "food", "kind": "object", "default_yaw": 0.0},
    {"type": "salad_dressing", "label": "沙拉酱瓶", "category": "food", "kind": "object", "default_yaw": 0.0},
    {"type": "milk", "label": "牛奶盒", "category": "food", "kind": "object", "default_yaw": 0.0},
    {"type": "orange_juice", "label": "橙汁盒", "category": "food", "kind": "object", "default_yaw": 0.0},
    {"type": "cream_cheese", "label": "奶油奶酪盒", "category": "food", "kind": "object", "default_yaw": 0.0},
    {"type": "butter", "label": "黄油盒", "category": "food", "kind": "object", "default_yaw": 0.0},
    {"type": "cookies", "label": "饼干盒", "category": "food", "kind": "object", "default_yaw": 0.0},
    {"type": "chocolate_pudding", "label": "巧克力布丁盒", "category": "food", "kind": "object", "default_yaw": 0.0},
    {"type": "macaroni_and_cheese", "label": "芝士通心粉盒", "category": "food", "kind": "object", "default_yaw": 0.0},
    {"type": "popcorn", "label": "爆米花盒", "category": "food", "kind": "object", "default_yaw": 0.0},
    {"type": "wine_bottle", "label": "红酒瓶", "category": "food", "kind": "object", "default_yaw": 0.0},
    # Mugs / Books / Misc
    {"type": "porcelain_mug", "label": "白瓷杯", "category": "misc", "kind": "object", "default_yaw": 0.0},
    {"type": "red_coffee_mug", "label": "红咖啡杯", "category": "misc", "kind": "object", "default_yaw": 0.0},
    {"type": "white_yellow_mug", "label": "白黄马克杯", "category": "misc", "kind": "object", "default_yaw": 0.0},
    {"type": "moka_pot", "label": "摩卡壶", "category": "misc", "kind": "object", "default_yaw": 0.0},
    {"type": "black_book", "label": "黑皮书", "category": "misc", "kind": "object", "default_yaw": 0.0},
    {"type": "yellow_book", "label": "黄皮书", "category": "misc", "kind": "object", "default_yaw": 0.0},
]

SUPPORTED_BASES = [
    {"suite": "libero_spatial", "task_id": 2, "label": "libero_spatial / task 2 (桌面基座)"},
    {"suite": "libero_object", "task_id": 0, "label": "libero_object / task 0 (地板基座)"},
    {"suite": "libero_10", "task_id": 0, "label": "libero_10 / task 0 (客厅桌基座)"},
]


def get_catalog():
    return {
        "arenas": ARENAS,
        "assets": ASSET_CATALOG,
        "asset_regions": ASSET_REGIONS,
        "supported_bases": SUPPORTED_BASES,
    }
