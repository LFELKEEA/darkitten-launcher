"""中文搜索词展开。

Modrinth 与 CurseForge 的搜索索引以英文项目名为主，直接输入「钠」
「机械动力」往往搜不到东西。这里维护一份常见 Mod / 插件 / 光影 /
材质包的中文别名表，把中文查询展开成英文项目名；一个中文词对应多个
候选项目时，分别搜索后合并去重。

只做本地映射，不调用翻译接口，也不把用户输入发到第三方。
"""
from __future__ import annotations

import re
from typing import Any

_CJK = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")

MOD = frozenset({"mod"})
PLUGIN = frozenset({"plugin"})
BOTH = frozenset({"mod", "plugin"})
SHADER = frozenset({"shader"})
RESOURCEPACK = frozenset({"resourcepack"})
MODPACK = frozenset({"modpack"})

# 常见繁体写法先归一成简体，别名表只维护一套。
_TRADITIONAL = str.maketrans(
    {
        "鈉": "钠", "鋰": "锂", "銣": "铷", "鐳": "镭", "銦": "铟",
        "鐵": "铁", "動": "动", "機": "机", "業": "业", "時": "时",
        "應": "应", "術": "术", "龍": "龙", "進": "进", "農": "农",
        "樂": "乐", "緻": "致", "儲": "储", "電": "电", "傳": "传",
        "圖": "图", "遠": "远", "處": "处", "區": "区", "塊": "块",
        "預": "预", "亞": "亚", "歷": "历", "補": "补", "寧": "宁",
        "靜": "静", "節": "节", "態": "态", "環": "环", "聲": "声",
        "腳": "脚", "畫": "画", "視": "视", "擴": "扩", "選": "选",
        "項": "项", "懶": "懒", "載": "载", "優": "优", "內": "内",
        "復": "复", "實": "实", "體": "体", "與": "与", "術": "术",
        "創": "创", "設": "设", "權": "权", "級": "级", "擊": "击",
        "敵": "敌", "寶": "宝", "獎": "奖", "務": "务", "員": "员",
        "場": "场", "單": "单", "統": "统", "計": "计", "錄": "录",
        "護": "护", "衛": "卫", "靈": "灵", "藥": "药", "礦": "矿",
        "網": "网", "絡": "络", "線": "线", "連": "连", "結": "结",
        "啟": "启", "閉": "闭", "關": "关", "開": "开", "發": "发",
        "燈": "灯", "聲": "声", "頁": "页", "頭": "头", "項": "项",
        "風": "风", "雲": "云", "夢": "梦", "歲": "岁", "萬": "万",
        "億": "亿", "點": "点", "錢": "钱", "銀": "银", "價": "价",
        "換": "换", "賣": "卖", "買": "买", "貨": "货", "車": "车",
        "廠": "厂", "庫": "库", "檔": "档", "據": "据", "讀": "读",
        "寫": "写", "書": "书", "筆": "笔", "記": "记", "憶": "忆",
        "機": "机", "體": "体", "檢": "检", "測": "测", "調": "调",
        "試": "试", "誤": "误", "錯": "错", "復": "复", "雜": "杂",
        "亂": "乱", "簡": "简", "單": "单", "雙": "双", "對": "对",
        "稱": "称", "變": "变", "轉": "转", "軸": "轴", "標": "标",
        "準": "准", "確": "确", "認": "认", "識": "识", "別": "别",
        "篩": "筛", "選": "选", "擇": "择", "尋": "寻", "找": "找",
        "幫": "帮", "助": "助", "問": "问", "題": "题", "答": "答",
        "討": "讨", "論": "论", "語": "语", "言": "言", "詞": "词",
        "編": "编", "輯": "辑", "組": "组", "織": "织", "織": "织",
    }
)

# 每项：中文别名、英文搜索词、适用类型。
_ENTRIES: tuple[
    tuple[tuple[str, ...], tuple[str, ...], frozenset[str]], ...
] = (
    # ---- 性能 / 渲染 ----
    (("钠", "钠优化", "钠模组"), ("Sodium",), MOD),
    (("锂", "锂优化"), ("Lithium",), MOD),
    (("磷",), ("Phosphor",), MOD),
    (("铁氧体核心", "铁氧体"), ("FerriteCore",), MOD),
    (("现代修复", "通用优化", "综合优化"), ("ModernFix",), MOD),
    (("即时渲染", "立即快速", "快速渲染"), ("ImmediatelyFast",), MOD),
    (("实体剔除", "实体渲染优化", "实体渲染"), ("Entity Culling",), MOD),
    (("快速加载", "世界加载", "加载优化"), ("Ksyxis", "ModernFix"), MOD),
    (("土星",), ("Saturn",), MOD),
    (("经验合并", "经验球合并", "经验优化"), ("Clumps",), MOD),
    (("金丝雀",), ("Canary",), MOD),
    (("镭", "镭优化"), ("Radium",), MOD),
    (("铷", "铷优化"), ("Rubidium",), MOD),
    (("嵌入式", "镁", "镁优化"), ("Embeddium",), MOD),
    (("眼睛", "光影加载器"), ("Oculus",), MOD),
    (("鸢尾花", "虹膜", "光影加载器"), ("Iris Shaders",), MOD),
    (("高清修复",), ("OptiFine",), MOD),
    (("钠扩展",), ("Sodium Extra",), MOD),
    (("钠选项",), ("Reese's Sodium Options",), MOD),
    (("铟",), ("Indium",), MOD),
    (("氪优化", "网络优化", "网络修复"), ("Krypton",), MOD),
    (("懒加载", "懒加载优化"), ("LazyDFU",), MOD),
    (("星光", "光照引擎"), ("Starlight",), MOD),
    (("光照优化",), ("ScalableLux", "Starlight"), MOD),
    (("N卡优化", "英伟达优化"), ("Nvidium",), MOD),
    (("渲染器", "渲染优化"), ("VulkanMod", "Sodium"), MOD),
    (("远景缓存", "远景优化"), ("Bobby",), MOD),
    (("帧率降低", "帧率限制", "限制帧率"), ("FPS Reducer",), MOD),
    (("动态帧率",), ("Dynamic FPS",), MOD),
    (("优化", "性能优化", "性能", "帧率"), ("Sodium", "Lithium", "FerriteCore", "ModernFix", "ImmediatelyFast"), MOD),
    (("内存优化", "内存"), ("FerriteCore", "Saturn", "Memory Leak Fix"), MOD),
    (("内存泄漏", "内存泄漏修复"), ("Memory Leak Fix",), MOD),
    (("方块实体优化", "方块实体"), ("Enhanced Block Entities",), MOD),
    (("剔除优化", "更多剔除"), ("More Culling",), MOD),
    (("修复模组", "Bug修复", "错误修复"), ("Debugify", "ModernFix"), MOD),
    (("区块预生成", "预生成", "区块生成"), ("Chunky",), BOTH),
    (("区块声明", "区块保护"), ("FTB Chunks", "Open Parties and Claims"), MOD),

    # ---- 界面 / 信息 ----
    (("小地图",), ("Xaero's Minimap", "JourneyMap"), MOD),
    (("世界地图", "大地图"), ("Xaero's World Map", "JourneyMap"), MOD),
    (("旅行地图", "地图"), ("JourneyMap", "Xaero's Minimap"), MOD),
    (("物品管理器", "合成表", "查看配方", "配方查看"), ("Just Enough Items", "Roughly Enough Items", "EMI"), MOD),
    (("配方",), ("Just Enough Items", "Roughly Enough Items", "EMI"), MOD),
    (("物品提示", "工具提示", "提示框"), ("Jade", "WTHIT", "Legendary Tooltips"), MOD),
    (("血量显示", "伤害显示"), ("Neat", "ToroHealth Damage Indicators"), MOD),
    (("按键冲突", "按键"), ("Controlling",), MOD),
    (("鼠标", "鼠标调整"), ("Mouse Tweaks",), MOD),
    (("背包整理", "物品整理", "整理"), ("Inventory Sorter", "Inventory Profiles Next"), MOD),
    (("模组菜单", "模组列表"), ("Mod Menu",), MOD),
    (("成就", "进度"), ("Better Advancements", "AdvancementInfo"), MOD),
    (("动画", "动作"), ("Not Enough Animations", "Fresh Animations"), MOD),
    (("第一人称",), ("First Person Model",), MOD),
    (("第三人称", "越肩视角"), ("Shoulder Surfing Reloaded",), MOD),
    (("缩放", "放大"), ("Zoomify", "Ok Zoomer"), MOD),
    (("皮肤",), ("SkinsRestorer",), PLUGIN),
    (("披风",), ("Capes",), MOD),
    (("F3", "调试信息"), ("BetterF3",), MOD),

    # ---- 科技 / 魔法 / 冒险 ----
    (("机械动力", "创造"), ("Create",), MOD),
    (("蒸汽铁路", "铁路"), ("Create: Steam 'n' Rails", "Railcraft"), MOD),
    (("植物魔法", "植物"), ("Botania",), MOD),
    (("匠魂",), ("Tinkers' Construct",), MOD),
    (("匠魂护甲",), ("Construct's Armory",), MOD),
    (("暮色森林", "暮色"), ("Twilight Forest",), MOD),
    (("等价交换", "等价"), ("ProjectE",), MOD),
    (("应用能源", "应用能源2", "AE2"), ("Applied Energistics 2",), MOD),
    (("通用机械",), ("Mekanism",), MOD),
    (("热力膨胀", "热力"), ("Thermal Expansion",), MOD),
    (("工业时代", "工业"), ("IndustrialCraft 2",), MOD),
    (("沉浸工程",), ("Immersive Engineering",), MOD),
    (("林业",), ("Forestry",), MOD),
    (("末影接口",), ("Ender IO",), MOD),
    (("龙之进化", "龙之研究"), ("Draconic Evolution",), MOD),
    (("血魔法",), ("Blood Magic",), MOD),
    (("神秘时代", "神秘"), ("Thaumcraft",), MOD),
    (("星辉魔法", "星辉"), ("Astral Sorcery",), MOD),
    (("新生魔艺",), ("Ars Nouveau",), MOD),
    (("魔法",), ("Botania", "Ars Nouveau", "Blood Magic"), MOD),
    (("科技",), ("Mekanism", "Thermal Expansion", "Immersive Engineering"), MOD),
    (("冒险",), ("Twilight Forest", "When Dungeons Arise"), MOD),
    (("地牢", "地下城"), ("When Dungeons Arise", "YUNG's Better Dungeons"), MOD),
    (("冰与火", "冰火"), ("Ice and Fire",), MOD),
    (("亚历克斯的生物", "生物"), ("Alex's Mobs", "Ice and Fire"), MOD),
    (("家具",), ("MrCrayfish's Furniture Mod", "Macaw's Furniture"), MOD),
    (("农业", "种田"), ("Farmer's Delight", "Croptopia", "Pam's HarvestCraft"), MOD),
    (("食物", "烹饪", "料理"), ("Farmer's Delight", "Cooking for Blockheads"), MOD),
    (("作物",), ("Croptopia", "Pam's HarvestCraft"), MOD),
    (("钓鱼",), ("Aquaculture", "Tide"), MOD),
    (("战斗",), ("Better Combat", "Epic Fight"), MOD),
    (("武器",), ("Simply Swords", "Epic Fight"), MOD),
    (("装备",), ("Apotheosis", "Silent Gear", "Tetra"), MOD),
    (("神化",), ("Apotheosis",), MOD),
    (("寂静装备",), ("Silent Gear",), MOD),
    (("工具",), ("Tetra", "Silent Gear"), MOD),
    (("附魔",), ("Apotheosis", "Enchantment Descriptions"), MOD),
    (("建筑", "建造"), ("Create", "Building Gadgets", "Building Wands"), MOD),
    (("飞机", "飞行器"), ("Immersive Aircraft",), MOD),
    (("汽车", "车辆"), ("Automobility",), MOD),
    (("村庄", "村民"), ("Easy Villagers", "Villager Trade Cycling"), MOD),
    (("灾厄", "袭击"), ("Illager Invasion",), MOD),

    # ---- 存储 / 背包 / 任务 ----
    (("精致背包", "背包"), ("Sophisticated Backpacks", "Traveler's Backpack"), MOD),
    (("旅行者背包",), ("Traveler's Backpack",), MOD),
    (("铁箱子", "箱子"), ("Iron Chests", "Sophisticated Storage"), MOD),
    (("抽屉",), ("Storage Drawers",), MOD),
    (("精致存储", "存储"), ("Refined Storage", "Applied Energistics 2", "Sophisticated Storage"), MOD),
    (("电脑", "编程"), ("ComputerCraft", "OpenComputers"), MOD),
    (("任务", "任务书"), ("FTB Quests", "Bountiful"), MOD),
    (("FTB任务", "FTB任务书"), ("FTB Quests",), MOD),
    (("队伍", "组队"), ("FTB Teams",), MOD),
    (("传送石碑", "传送"), ("Waystones",), MOD),
    (("指南", "手册"), ("Patchouli", "GuideME"), MOD),
    (("自定义模型", "模型"), ("GeckoLib",), MOD),

    # ---- 联机 / 库 ----
    (("联机", "连接"), ("Essential Mod", "e4mc", "World Host"), MOD),
    (("局域网", "内网穿透"), ("World Host", "e4mc"), MOD),
    (("领地", "圈地"), ("Open Parties and Claims", "FTB Chunks"), MOD),
    (("前置库", "前置"), ("Fabric API", "Architectury API", "Cloth Config API"), MOD),
    (("架构", "架构API"), ("Architectury API",), MOD),
    (("布匹配置", "配置库"), ("Cloth Config API",), MOD),
    (("饰品", "饰品栏"), ("Curios API", "Trinkets"), MOD),
    (("脚本", "魔改"), ("KubeJS", "CraftTweaker"), MOD),

    # ---- 光影 / 材质 / 整合包 ----
    (("光影", "光影包"), ("Complementary Reimagined", "BSL Shaders", "Iris Shaders"), SHADER),
    (("原版光影", "原版风格光影"), ("Complementary Reimagined", "BSL Shaders"), SHADER),
    (("材质包", "材质"), ("Faithful 32x", "Stay True", "Fresh Animations"), RESOURCEPACK),
    (("原版材质", "原版风格"), ("Faithful 32x", "Stay True"), RESOURCEPACK),
    (("整合包", "模组包"), ("All the Mods", "Better MC", "RLCraft"), MODPACK),
    (("空岛", "空岛整合"), ("SkyFactory", "All the Mods"), MODPACK),
    (("冒险整合", "冒险整合包"), ("RLCraft", "Better MC"), MODPACK),

    # ---- 插件：基础 / 权限 / 经济 ----
    (("基础插件", "基础指令", "基础"), ("EssentialsX",), PLUGIN),
    (("经济", "经济插件"), ("EssentialsX", "Vault", "CMI"), PLUGIN),
    (("经济前置", "保险库"), ("Vault",), PLUGIN),
    (("权限组", "权限"), ("LuckPerms",), PLUGIN),
    (("变量", "占位符"), ("PlaceholderAPI",), PLUGIN),
    (("综合管理", "管理插件"), ("CMI", "EssentialsX"), PLUGIN),

    # ---- 插件：世界 / 领地 / 保护 ----
    (("世界编辑", "创世神"), ("WorldEdit", "FastAsyncWorldEdit"), PLUGIN),
    (("异步世界编辑", "异步创世神"), ("FastAsyncWorldEdit",), PLUGIN),
    (("世界守护", "世界保护", "保护"), ("WorldGuard",), PLUGIN),
    (("核心保护", "方块记录", "回滚", "防熊"), ("CoreProtect",), PLUGIN),
    (("领地", "圈地", "防破坏"), ("GriefPrevention", "Residence"), PLUGIN),
    (("地皮", "地皮插件"), ("PlotSquared",), PLUGIN),
    (("多世界",), ("Multiverse-Core",), PLUGIN),
    (("清理", "清道夫", "掉落物清理"), ("ClearLag",), PLUGIN),
    (("区块预生成", "预生成"), ("Chunky",), PLUGIN),

    # ---- 插件：商店 / 经济扩展 ----
    (("商店", "商店插件"), ("QuickShop", "ShopGUIPlus", "ChestShop"), PLUGIN),
    (("箱子商店",), ("ChestShop",), PLUGIN),
    (("GUI商店", "界面商店"), ("ShopGUIPlus",), PLUGIN),
    (("拍卖行", "拍卖"), ("AuctionHouse",), PLUGIN),
    (("出售", "回收"), ("SellGUI", "EconomyShopGUI"), PLUGIN),
    (("点券", "点券插件"), ("PlayerPoints", "TokenManager"), PLUGIN),

    # ---- 插件：玩法 ----
    (("职业",), ("Jobs",), PLUGIN),
    (("技能", "RPG技能"), ("mcMMO", "Aurelium Skills"), PLUGIN),
    (("自定义怪物", "精英怪"), ("MythicMobs", "EliteMobs", "InfernalMobs"), PLUGIN),
    (("怪物等级", "怪物强化"), ("LevelledMobs",), PLUGIN),
    (("NPC", "公民"), ("Citizens",), PLUGIN),
    (("全息", "全息文字"), ("DecentHolograms", "HolographicDisplays"), PLUGIN),
    (("计分板", "玩家列表"), ("TAB", "FeatherBoard"), PLUGIN),
    (("菜单", "菜单插件"), ("DeluxeMenus", "ChestCommands"), PLUGIN),
    (("宝箱", "抽奖箱"), ("CrazyCrates", "ExcellentCrates"), PLUGIN),
    (("投票", "投票奖励"), ("Votifier", "VotingPlugin"), PLUGIN),
    (("聊天", "聊天管理"), ("EssentialsX Chat", "ChatControl"), PLUGIN),
    (("服务器列表", "MOTD"), ("ServerListPlus",), PLUGIN),
    (("排行榜",), ("AjLeaderboards",), PLUGIN),
    (("统计", "玩家统计"), ("Plan",), PLUGIN),
    (("脚本", "脚本插件"), ("Skript", "Denizen"), PLUGIN),
    (("自定义物品", "自定义模型"), ("ItemsAdder", "Oraxen", "ExecutableItems"), PLUGIN),
    (("模型", "模型引擎"), ("ModelEngine",), PLUGIN),
    (("附魔", "自定义附魔"), ("AdvancedEnchantments", "EcoEnchants"), PLUGIN),
    (("头颅", "头颅库"), ("HeadDatabase",), PLUGIN),
    (("坐下",), ("GSit",), PLUGIN),

    # ---- 插件：反作弊 / 管理 ----
    (("反作弊", "外挂检测"), ("GrimAC", "Vulcan", "Matrix"), PLUGIN),
    (("封禁", "封禁系统"), ("LiteBans", "AdvancedBan", "LibertyBans"), PLUGIN),
    (("跨版本", "版本兼容"), ("ViaVersion", "ViaBackwards"), PLUGIN),
    (("协议库",), ("ProtocolLib",), PLUGIN),
    (("基岩互通", "基岩版", "手机服"), ("Geyser-Spigot", "Floodgate"), PLUGIN),
    (("基岩验证",), ("Floodgate",), PLUGIN),
    (("Discord", "聊天桥接"), ("DiscordSRV",), PLUGIN),
)

# 长别名优先匹配，避免「钠」抢在「钠扩展」前面。
_LOOKUP = tuple(
    sorted(
        (
            (alias, terms, kinds)
            for aliases, terms, kinds in _ENTRIES
            for alias in aliases
        ),
        key=lambda item: (-len(item[0]), item[0]),
    )
)

MERGE_FETCH_LIMIT = 50


def has_cjk(text: str) -> bool:
    return bool(_CJK.search(str(text or "")))


def _compact(text: str) -> str:
    text = str(text or "").translate(_TRADITIONAL).lower()
    return re.sub(r"[\s\W_]+", "", text, flags=re.UNICODE)


def expand_query(query: str, *, kind: str = "mod", max_terms: int = 3) -> list[str]:
    """把中文查询展开成英文搜索词。

    非中文查询原样返回；中文但不在别名表里时也原样返回，保留服务端
    自身对中文项目名的匹配能力。
    """
    text = str(query or "").strip()
    if not text:
        return []
    if not has_cjk(text):
        return [text]
    compact = _compact(text)
    kind = str(kind or "mod").strip().lower()
    terms: list[str] = []
    seen: set[str] = set()
    matched: list[str] = []
    for alias, candidates, kinds in _LOOKUP:
        if kind not in kinds:
            continue
        if alias not in compact:
            continue
        # 已经命中更长的别名时，忽略被它包含的短别名，
        # 比如「钠扩展」不再额外展开出「钠」。
        if any(alias in longer and alias != longer for longer in matched):
            continue
        matched.append(alias)
        for term in candidates:
            key = term.lower()
            if key in seen:
                continue
            seen.add(key)
            terms.append(term)
            if len(terms) >= max(1, int(max_terms)):
                return terms
    return terms or [text]


def merge_pages(
    pages: list[dict[str, Any]], offset: int, limit: int
) -> dict[str, Any]:
    """把多个搜索词的结果按轮询顺序合并，并按原分页参数切片。

    单看某一页时各搜索词都有机会出现在前面；重复项目只保留第一次出现。
    total_hits 取各页总数之和与实际取回条数的较小值，保证分页器不会
    指向根本不存在的页。
    """
    offset = max(0, int(offset))
    limit = max(1, int(limit))
    buckets: list[list[dict[str, Any]]] = []
    for page in pages:
        hits = page.get("hits") if isinstance(page, dict) else None
        buckets.append(
            [hit for hit in hits if isinstance(hit, dict)]
            if isinstance(hits, list)
            else []
        )
    merged: list[dict[str, Any]] = []
    seen: set[str] = set()
    longest = max((len(bucket) for bucket in buckets), default=0)
    for index in range(longest):
        for bucket in buckets:
            if index >= len(bucket):
                continue
            hit = bucket[index]
            key = str(
                hit.get("project_id")
                or hit.get("slug")
                or hit.get("id")
                or ""
            ).strip().lower()
            if not key:
                key = f"#{len(merged)}"
            if key in seen:
                continue
            seen.add(key)
            merged.append(hit)

    raw_total = 0
    for page in pages:
        if not isinstance(page, dict):
            continue
        try:
            raw_total += int(page.get("total_hits") or 0)
        except (TypeError, ValueError):
            pass
        if not page.get("total_hits"):
            hits = page.get("hits")
            raw_total += len(hits) if isinstance(hits, list) else 0
    pool_cap = sum(len(bucket) for bucket in buckets)
    total = min(raw_total, pool_cap) if pool_cap else 0
    return {
        "hits": merged[offset : offset + limit],
        "total_hits": total,
        "offset": offset,
        "limit": limit,
    }
