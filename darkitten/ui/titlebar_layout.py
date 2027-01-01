"""顶栏在窄窗口下的取舍顺序：先保品牌，再压导航内边距，最后才藏名字。

窗口最窄时（约 980 逻辑像素）十个导航标签本来就要收窄内边距才能完整
显示；如果一上来就先把左上角的品牌名收掉，看起来就像界面被改过。
这里把顺序固定成：品牌 > 导航内边距 > 账户文字 > 下载胶囊。
"""

from __future__ import annotations

LEFT_BASE = 63          # 左边距 + logo + logo 后间距
BRAND_GAP = 18
RIGHT_FIXED = 156       # 反馈按钮、两个胶囊的间距与三个窗口按钮
COMPACT_ACCOUNT = 47
COMPACT_DOWNLOAD = 48


def pick_titlebar_combo(
    width: int,
    brand_w: int,
    nav_need: tuple[int, ...],
    account_full: int,
    download_full: int,
) -> tuple[bool, bool, bool, int]:
    """返回 (品牌, 账户全称, 下载胶囊完整, 导航内边距档位)。

    ``nav_need`` 是各内边距档位下全部导航按钮加按钮间距的宽度和。
    """

    def need(
        brand: bool, full_account: bool, full_download: bool, level: int
    ) -> int:
        left = LEFT_BASE + ((BRAND_GAP + brand_w) if brand else 0)
        account = account_full if full_account else COMPACT_ACCOUNT
        download = download_full if full_download else COMPACT_DOWNLOAD
        return left + RIGHT_FIXED + download + account + nav_need[level]

    combos = (
        (True, True, True, 0),
        (True, True, False, 0),
        (True, False, False, 0),
        (True, False, False, 1),
        (True, False, False, 2),
        (True, False, False, 3),
        (False, False, False, 1),
        (False, False, False, 2),
    )
    for combo in combos:
        if width >= need(*combo):
            return combo
    return combos[-1]
