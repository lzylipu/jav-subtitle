"""布局：右侧必须铺满，清理要在「库与任务」里而不是设置页。

这三个都是用户当场指出来的问题：
1. 设置页右边空一大片 —— 因为 form 上有个 max-width:1000px；
2. 清理与重置被塞进设置页，但它其实是「库与任务」的功能；
3. 手机上把表格第二列（目录 / 状态）直接藏掉了。
"""
import re
import unittest
from pathlib import Path

from tests import env  # noqa: F401  (设置 DATA_DIR 等环境变量)

HTML = Path(__file__).resolve().parent.parent / "app" / "static" / "index.html"


def html() -> str:
    return HTML.read_text(encoding="utf-8")


class ShellFillsWidthTest(unittest.TestCase):
    def test_shell_is_fixed_sidebar_plus_flexible_main(self):
        css = html()
        self.assertIn(".shell{display:grid;grid-template-columns:248px minmax(0,1fr)", css)

    def test_form_has_no_pixel_max_width(self):
        css = html()
        # max-width:1000px 就是右侧留白 650px 的元凶
        self.assertNotRegex(css, r"form\{[^}]*max-width:\s*\d+px")
        self.assertIn("form{display:grid;grid-template-columns:1fr;gap:12px;max-width:100%;min-width:0}", css)

    def test_settings_cards_stack_vertically(self):
        """设置页一律单列纵向：不许再出现瀑布流/横向多列（用户嫌挤）"""
        css = html()
        self.assertIn("#setCards{display:grid;grid-template-columns:minmax(0,1fr);gap:14px}", css)
        self.assertNotIn("column-width:420px", css)
        self.assertNotIn("#setCards form{display:contents}", css)
        # 卡片内部按宽度自动分列，长字段用 .w 占整行
        self.assertRegex(css, r"fieldset\{[^}]*grid-template-columns:repeat\(auto-fit,minmax\(260px,1fr\)\)")
        self.assertIn(".w{grid-column:1/-1}", css)
        # 媒体与语言：根目录 / 源语言 / 目标语言同一行，2:1:1
        self.assertIn("fieldset.c211{grid-template-columns:minmax(0,2fr) minmax(0,1fr) minmax(0,1fr)}", css)
        self.assertIn('<fieldset class="c211"><div class="fsTitle">媒体与语言</div>', html())
        self.assertNotIn('<label class="w">媒体根目录', html())
        self.assertNotIn("repeat(2,minmax(0,1fr))}\n.fsTitle", css)
        # 渠道配置区同样按宽度自动分列；min(260px,100%) 保证塞进窄档时不撑破卡片
        self.assertIn(".chCfg{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(260px,100%),1fr));gap:12px 14px}", css)

    def test_asr_checkboxes_share_one_row(self):
        """三个复选框同一行；那句「关掉会快约 20 倍」的长说明已删"""
        page = html()
        start = page.index('<div class="chkRow">')
        end = page.index("</div>", start)
        block = page[start:end]
        for name in ("asr_word_timestamps", "keep_japanese_srt", "overwrite_existing"):
            self.assertIn(f'name="{name}"', block)
        self.assertNotIn("关掉会快约 20 倍", page)
        self.assertIn(".chkRow{grid-column:1/-1;display:grid;"
                      "grid-template-columns:repeat(auto-fit,minmax(240px,1fr))", html())

    def test_library_columns_fit_seven_cells(self):
        """媒体库：勾选 / 目录 / 视频 / 已完成 / 未处理 / 队列中 / 失效 七格，
        失效单独一列 —— 塞进「未处理」格里用户看不见，也就不知道点哪清。"""
        page = html()
        self.assertIn('<col style="width:34px"><col style="width:26%"><col style="width:14%">'
                      '<col style="width:14%"><col style="width:18%"><col style="width:14%">'
                      '<col style="width:14%">', page)
        self.assertIn("<th>失效</th>", page)
        self.assertIn("#libView table{min-width:280px;table-layout:fixed}", page)

    def test_translation_channels_and_rhythm_share_one_card(self):
        """渠道顺序和节奏成本合并成一张卡片：渠道在前，节奏在后"""
        page = html()
        start = page.index('<div class="fsTitle">翻译（渠道顺序 + 节奏）</div>')
        end = page.index("</fieldset>", start)
        block = page[start:end]
        self.assertIn('class="chList"', block)
        self.assertIn("节奏与成本", block)
        self.assertLess(block.index('class="chList"'), block.index("节奏与成本"))
        for name in ("translation_batch_size", "daily_char_budget", "tm_enabled"):
            self.assertIn(f'name="{name}"', block)
        # 原来那张独立卡片不许再存在
        self.assertNotIn('<div class="fsTitle">翻译节奏与成本</div>', page)
        self.assertIn(".trRow{grid-column:1/-1;display:grid;"
                      "grid-template-columns:repeat(auto-fit,minmax(220px,1fr))", html())

    def test_jobs_action_column_keeps_buttons_on_one_row(self):
        """操作列给足 120px 固定宽；视频收窄、消息吃掉剩余宽度"""
        page = html()
        self.assertIn('<col style="width:24%"><col style="width:8%"><col style="width:14%"><col><col style="width:120px">', page)
        self.assertIn("th.act,td.act{white-space:nowrap;width:120px}", page)
        self.assertIn("#jobsView table{min-width:620px}", page)
        self.assertIn('<th class="act">操作</th>', page)
        self.assertIn('<td class="act">', page)

    def test_stack_is_two_columns_on_desktop_one_column_on_mobile(self):
        """桌面必须左右两栏（左媒体库 1fr / 右任务 2fr），只有窄屏才上下堆。
        用户明确要求：桌面别改成上下，那个框会被压得看不见几行。"""
        page = html()
        self.assertIn(".stack{flex:1 1 auto;min-height:0;display:grid;", page)
        self.assertIn("grid-template-columns:minmax(0,1fr) minmax(0,2fr);gap:12px}", page)
        # 窄屏落到上下堆：两块固定的 10 行高表格（见 test_mobile_lists_are_exactly_ten_rows）
        self.assertIn(".stack{flex:0 0 auto;display:flex;flex-direction:column}", page)
        self.assertIn("#libView{flex:0 0 auto;height:auto}", page)
        self.assertIn("#jobsView{flex:0 0 auto;min-height:0;height:auto}", page)
        # 桌面不许有固定高度把媒体库压成一条
        self.assertNotIn("#libView{flex:0 0 auto;height:clamp(240px,38vh", page)
        self.assertNotIn("height:clamp(220px,40vh,330px)", page)

    def test_jobs_toolbar_is_three_buttons_and_two_filters(self):
        """任务栏只留 启动 / 终止 / 重试 + 两个下拉。

        去掉「停止」（语义和「终止」重叠）和「按路径搜索」（搜出来也只能点记录/删除，
        下面没有批量操作，等于多一个没人用的框）。「删除已失效」挪去媒体库那边。
        「重试全部失败」长文案压成「重试」，三个键才等宽（手机上图省得参差不齐）。
        """
        page = html()
        start = page.index('<div id="jobsView"')
        bar_start = page.index('<div class="bar jobBar">', start)
        bar = page[bar_start:page.index('</div>', bar_start)]
        self.assertIn('id="queueStart"', bar)
        self.assertIn('id="queueTerminate"', bar)
        self.assertIn('id="retryAll"', bar)
        self.assertIn('>重试<', bar)
        self.assertIn('id="statusFilter"', bar)
        self.assertIn('id="stageFilter"', bar)
        self.assertNotIn('queueStop', page, "「停止」已从界面去掉")
        self.assertNotIn('id="search"', page, "搜索框已去掉")
        self.assertNotIn('id="purgeRemoved"', bar, "删除已失效不该在任务栏")

    def test_toolbars_share_one_geometry(self):
        """两个工具栏同一套尺寸：按钮和下拉同高 38px、间距 8px、按钮等宽。

        用户实测骂过一次：「移动端那个启动/终止那些玩意儿还能大小不一样」——
        按钮按文字长短各自撑宽 + 手机端 padding 被另一条规则盖掉，就参差不齐了。
        """
        page = html()
        # 任务栏：桌面三个 auto 等宽键 + 两个各吃一份剩余宽度的下拉
        self.assertIn(".bar.jobBar{display:grid;grid-template-columns:auto auto auto "
                      "minmax(0,1fr) minmax(0,1fr);", page)
        self.assertIn(".jobBar>button{display:inline-flex;align-items:center;justify-content:center;\n"
                      "  height:38px;min-width:84px;padding:0 14px;font-size:14px;", page)
        self.assertIn(".jobBar>select{height:38px;min-width:0;width:auto;padding:0 10px;font-size:14px}", page)
        # 媒体库栏：同一高度，桌面一行排开
        self.assertIn(str(".bar.libBar{display:flex;gap:6px;align-items:stretch;margin:0 0 14px;flex:0 0 auto}"), page)
        self.assertIn(".libBar>button{display:inline-flex;align-items:center;justify-content:center;\n"
                      "  height:38px;", page)
        # 窄屏：三按钮三等分一行 + 两下拉二等分一行，媒体库 2×2
        narrow = page[page.index("@media(max-width:1024px){"):page.index("@media(max-width:760px){\n  /* 手机端两个列表")]
        self.assertIn(".bar.jobBar{grid-template-columns:repeat(6,minmax(0,1fr));", narrow)
        self.assertIn(".jobBar>button{grid-column:span 2;min-width:0;", narrow)
        self.assertIn(".jobBar>select{grid-column:span 3;", narrow)
        self.assertIn(".bar.libBar{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:8px}", narrow)
        # 手机那条 .bar>.ghost 的 padding 规则不许再盖掉两个新工具栏
        self.assertIn(".bar:not(.jobBar):not(.libBar)>.ghost,", page)
        # 用双类压过基础 .bar{display:flex}，否则 grid 根本生效不了（踩过一次）
        self.assertNotIn("\n.jobBar{display:grid", page)
        self.assertNotIn("\n.libBar{display:flex", page)

    def test_no_pagination_in_jobs_list(self):
        """任务列表不要「上一页/下一页」：改成框内滚动 + 滚到底自动续。

        用户原话：「不要再有下一页了……内容多的话就在这十行这，然后就开始有这种下滑」。
        """
        page = html()
        self.assertNotIn('class="pager"', page)
        self.assertNotIn('id="pageInfo"', page)
        self.assertNotIn('<button class="ghost mini" id="prev">', page)
        self.assertNotIn('<button class="ghost mini" id="next">', page)
        self.assertNotIn(".pager{", page)
        # 续页靠滚动事件的 append，不许再写回 innerHTML 把滚出来的丢掉
        self.assertIn("async function loadMoreJobs(wrap)", page)
        self.assertIn("$('rows').insertAdjacentHTML('beforeend'", page)
        self.assertIn("addEventListener('scroll'", page)
        self.assertIn('id="jobsMoreHint"', page)

    def test_mobile_lists_are_exactly_ten_rows(self):
        """手机端两个列表固定 10 行高，内容多就在框里滚。

        高度必须由变量算：行高锁死 + 表头高 + 2px 容器边框，
        少算边框那条就只剩 9 行多（实测 436px 里 10 行差 4px 塞不下）。
        """
        page = html()
        narrow = page[page.index("@media(max-width:760px){"):]
        self.assertIn(":root{--rowh:40px;--thead:34px}", narrow)
        self.assertIn("height:calc(10 * var(--rowh) + var(--thead) + 2px)", narrow)
        self.assertIn("#libView th,#jobsView th{height:var(--thead);", narrow)
        self.assertIn("#libView tbody tr,#jobsView tbody tr{height:var(--rowh)}", narrow)
        # 手机上任务行的第二行路径和进度条要隐掉，行高才锁得住
        self.assertIn("#jobsView td.path .hint,#jobsView .prog{display:none}", narrow)
        self.assertIn("#libView{flex:0 0 auto;height:auto}", narrow)
        self.assertIn("#jobsView{flex:0 0 auto;min-height:0;height:auto}", narrow)

    def test_list_bottom_keeps_radius_without_fade(self):
        """列表底部保留完整圆角，不再用透明渐变制造阴影或残影。"""
        page = html()
        self.assertNotIn(".tablewrap.more table", page)
        self.assertNotIn("mask-image:linear-gradient(to bottom", page)
        self.assertIn("border-radius:16px;background:var(--fill);background-clip:padding-box", page)

    def test_both_panes_share_one_vertical_rhythm(self):
        """两栏使用相同的两行标题和 head14/bar14/meta12 垂直间距。"""
        page = html()
        self.assertIn(".paneHead{display:block;height:auto;min-height:0;margin:0 0 14px;overflow:visible;flex:0 0 auto}", page)
        self.assertIn(".paneHead .hint{display:block;margin:2px 0 0;line-height:18px;\n"
                      "  white-space:normal;overflow:visible;text-overflow:clip}", page)
        self.assertIn(".bar.jobBar{display:grid;grid-template-columns:auto auto auto "
                      "minmax(0,1fr) minmax(0,1fr);\n  gap:8px;align-items:stretch;margin:0 0 14px;flex:0 0 auto}", page)
        self.assertIn(".bar.libBar{display:flex;gap:6px;align-items:stretch;margin:0 0 14px;flex:0 0 auto}", page)
        self.assertIn(".metaRow{display:flex;align-items:center;gap:8px;height:24px;min-height:24px;\n"
                      "  margin:0 0 12px;font-size:12px;color:var(--muted);overflow:hidden;flex:0 0 auto", page)
        self.assertNotIn('class="infoLine"', page)
        self.assertNotIn('class="scrollHint"', page)
        # 两栏各一个 metaRow，且都在表格前面（不许有一栏把提示放表格后面）
        for pane_id in ('libView', 'jobsView'):
            start = page.index('<div id="%s"' % pane_id)
            end = page.index('</div>\n  </div>', start)
            block = page[start:end]
            self.assertEqual(block.count('class="metaRow"'), 1, '%s 只能有一行次要信息' % pane_id)
            self.assertLess(block.index('class="metaRow"'), block.index('class="tablewrap"'),
                            '%s 的次要行必须在表格之前' % pane_id)
            self.assertEqual(block.count('class="tablewrap"'), 1)
        # 手机上 stack 不许 flex:1（会把任务卡片拉满整屏，卡片底下一大片空白）
        narrow = page[page.index("@media(max-width:760px){"):]
        self.assertIn(".stack{flex:0 0 auto;display:flex;flex-direction:column}", narrow)
        self.assertIn("#jobsView{flex:0 0 auto;min-height:0;height:auto}", narrow)

    def test_purge_button_lives_in_library_toolbar(self):
        """失效记录是索引的事：按钮在媒体库里，跟「索引」同一栏，紧挨着汇总数字"""
        page = html()
        start = page.index('<div id="libView"')
        end = page.index('<div class="tablewrap">', start)
        block = page[start:end]
        self.assertIn('id="purgeRemoved"', block)
        self.assertIn('id="reindex"', block)
        self.assertIn('<div class="metaRow">', block, "要和路径同一行，不占按钮排")

    def test_default_password_banner_can_actually_hide(self):
        """横幅用了 display:flex，hidden 属性会被 CSS 盖住 —— 改完口令也消失不了。
        必须有一条 .banner[hidden]{display:none} 兜着。"""
        page = html()
        self.assertIn('<div id="defaultPwdBanner" class="banner" hidden>', page)
        self.assertIn(".banner[hidden]{display:none", page)

    def test_account_fields_sit_on_one_row(self):
        """用户名 + 新口令就几个字符，必须并排一行，不许各自拉满整宽占两行"""
        css = html()
        self.assertIn("#accountForm fieldset{grid-template-columns:repeat(2,minmax(0,1fr))", css)
        page = html()
        start = page.index('<form id="accountForm">')
        block = page[start:page.index("</form>", start)]
        self.assertEqual(block.count("<label>"), 2)

    def test_setcards_wrapper_exists(self):
        page = html()
        start = page.index('<div id="setCards">')
        end = page.index("</section>", start)
        block = page[start:end]
        for form_id in ("accountForm", "settings", "aiform"):
            self.assertIn(f'<form id="{form_id}">', block)
            self.assertLess(start, page.index(f'<form id="{form_id}">'))


class CleanupMovedToMainTest(unittest.TestCase):
    """清理属于「库与任务」，两个面板各有一个「清理…」入口，设置页不再有它。"""

    def _view(self, marker: str) -> str:
        page = html()
        start = page.index(marker)
        return page[start:page.index("</section>", start)]

    def test_settings_page_has_no_cleanup_block(self):
        block = self._view('<section id="setView"')
        for gone in ("cleanForm", "清理与重置", "cleanPreview", "cleanRun"):
            self.assertNotIn(gone, block)

    def test_only_library_has_cleanup_button(self):
        """清理入口只留媒体库一个，任务面板不许再放（用户要求删掉）"""
        stack = self._view('<section id="stackView"')
        self.assertIn('id="cleanFromLib"', stack)
        self.assertNotIn('cleanFromJobs', stack)
        self.assertNotIn('>清理…<', stack)
        self.assertIn('>清理</button>', stack)

    def test_cleanup_dialog_has_the_controls(self):
        page = html()
        self.assertIn('<dialog id="cleanDlg">', page)
        for el_id in ("cleanScope", "cleanUseLib", "cleanPreview", "cleanRun",
                      "cleanCancel", "cleanOut", "cleanScopeHint"):
            self.assertIn(f'id="{el_id}"', page)
        self.assertEqual(len(re.findall(
            r'name="item" value="(?:jobs|orphans|index|work|audio|tm)"', page)), 6)
        self.assertNotIn('value="subtitles"', page, "媒体库字幕不允许作为清理项")

    def test_dialog_is_not_a_form_so_stray_enter_cant_submit(self):
        page = html()
        start = page.index('<dialog id="cleanDlg">')
        block = page[start:page.index("</dialog>", start)]
        self.assertNotIn('type="submit"', block)


class ChannelRowTest(unittest.TestCase):
    """三档渠道必须同一行，第三档只留免费的两个，所以要窄一些"""

    def test_channel_slots_share_one_row(self):
        css = html()
        m = re.search(r"\.chList\{([^}]*)\}", css)
        self.assertIsNotNone(m)
        self.assertIn("grid-template-columns:minmax(0,1fr) minmax(0,1fr) minmax(0,.6fr)", m.group(1))

    def test_channels_stack_on_mobile(self):
        css = html()
        self.assertIn(".chList{grid-template-columns:1fr}", css)

    def test_third_slot_only_offers_free_channels(self):
        page = html()
        start = page.index('class="chPick" data-slot="2"')
        block = page[start:page.index("</select>", start)]
        values = re.findall(r'<option value="([^"]*)"', block)
        self.assertEqual(values, ["", "bing", "google"])

    def test_scrape_test_button_sits_right_after_hourly_limit(self):
        page = html()
        limit = page.index('name="scrape_hourly_limit"')
        bar = page.index('id="scrapeTest"')
        self.assertLess(limit, bar)
        between = page[limit:bar]
        self.assertNotIn('id="scrapeList"', between)

    def test_scrape_test_button_stays_on_the_same_row_as_hourly_limit(self):
        """"测试刮削" 塞进输入框那一格，保证同一行同一高度"""
        page = html()
        self.assertIn('<fieldset class="scrapeGrid">', page)
        self.assertIn("fieldset.scrapeGrid{grid-template-columns:minmax(0,1fr) minmax(0,1fr) minmax(0,1.5fr)}", page)
        self.assertIn(".hrsRow{display:flex;gap:8px;align-items:center;min-width:0}", page)
        # 按钮必须写在 scrape_hourly_limit 那个 fieldset 里，且不再单独占一格
        start = page.index('name="scrape_hourly_limit"')
        block = page[start:page.index("</label>", start)]
        self.assertIn('id="scrapeTest"', block)
        self.assertNotIn('class="bar scrapeBar"', page)
        # 手机断点要回单列，否则窄屏塞三个会挤爆
        self.assertIn("fieldset.scrapeGrid,#accountForm fieldset", page)

    def test_scrape_hints_share_one_row(self):
        """流程说明和刮削状态同一行，靠 .scrapeFoot 的 flex 排"""
        page = html()
        self.assertIn('<div class="scrapeFoot">', page)
        self.assertIn(".scrapeFoot{grid-column:1/-1;display:flex;flex-wrap:wrap;gap:4px 20px;align-items:baseline;justify-content:space-between}", page)
        start = page.index('<div class="scrapeFoot">')
        block = page[start:page.index("</fieldset>", start)]
        self.assertIn('id="scrapeList"', block)


class MobileTest(unittest.TestCase):
    def test_table_columns_are_not_hidden_on_mobile(self):
        css = html()
        self.assertNotIn("th:nth-child(2),td:nth-child(2){display:none}", css)
        self.assertIn("table{min-width:560px}", css)

    def test_narrow_screens_use_five_stat_columns(self):
        css = html()
        self.assertIn("@media(max-width:480px)", css)
        self.assertIn("grid-template-columns:repeat(5,minmax(0,1fr))", css)

    def test_empty_state_text_is_not_cut_by_horizontal_scroll(self):
        css = html()
        self.assertIn(".tablewrap:has(td.empty) table{min-width:0}", css)


class GlassPolishTest(unittest.TestCase):
    """二轮 UI 打磨：悬浮不做黑底、表头贴圆角、日志不撑满屏、主题切换不拖沓。"""

    def test_hover_uses_light_glass_not_field(self):
        css = html()
        self.assertIn("--hover:rgba(255,255,255,.58)", css)
        self.assertIn("--hover:rgba(255,255,255,.12)", css)
        self.assertIn("button:hover{background:var(--hover)}", css)
        self.assertIn("tbody tr:hover td{background:var(--hover)}", css)
        self.assertIn(".foot button:hover{background:var(--hover)", css)

    def test_light_theme_underlay_is_not_dark(self):
        css = html()
        # 亮色底不能再用暗色 stage-underlay（会让整页显得发黑）
        self.assertIn("--bg-filter:saturate(1.05) brightness(1.12)", css)
        self.assertIn("--stage-underlay:#dfe7ef", css)

    def test_table_header_corners_follow_container_radius(self):
        css = html()
        self.assertIn(".tablewrap th:first-child{border-top-left-radius:15px}", css)
        self.assertIn(".tablewrap th:last-child{border-top-right-radius:15px}", css)

    def test_mobile_log_pane_does_not_stretch_full_height(self):
        css = html()
        self.assertIn("#logView{flex:0 0 auto;height:auto}", css)
        self.assertIn("#logView .tablewrap{flex:0 0 auto;overflow:auto;max-height:420px}", css)

    def test_theme_background_transition_is_snappy(self):
        css = html()
        self.assertIn("transition:filter .18s ease", css)
        self.assertIn("transition:background .18s ease", css)

    def test_mobile_logout_is_compact_not_full_width_bar(self):
        """手机端退出登录收成右上角小按钮，别占整行大框把日志内容往下顶。"""
        css = html()
        self.assertIn("aside .foot{display:flex;justify-content:flex-end;margin-top:4px;padding-top:4px;border-top:0}", css)
        self.assertIn("aside .foot button{width:auto;height:32px;padding:0 13px;font-size:12.5px", css)
        # 头部不再被 min-height:100vh 的网格拉伸：header 内容高度即高度，日志内容紧跟其后
        self.assertIn(".shell{grid-template-columns:1fr;align-content:start}", css)
        self.assertIn("aside{position:static;align-self:start", css)


if __name__ == "__main__":
    unittest.main()
