// 液态玻璃外壳：把 .liquid-stage 里的 <img> 当舞台，用 WebGL 折射层画 aside / 面板 / 导航选中态。
// 库：ybouane/liquidglass（MIT），DOM 只负责排版，材质全部由 GL 画。
import { LiquidGlass } from "/static/liquidglass.js";

const root = document.getElementById("glassRoot");
if (root) {
  const $id = (i) => document.getElementById(i);
  const L = {
    aside: $id("asideGlass"),
    pane1: $id("paneGlass1"),
    pane2: $id("paneGlass2"),
    stats: $id("statsGlass"),
    nav: $id("navGlass"),
    button: $id("buttonGlass"),
  };
  const layerEls = Object.values(L).filter(Boolean);
  const touchLayout = () => window.matchMedia("(max-width:760px)").matches;

  // 大面板：zRadius 决定"边缘折射带"有多厚。给到 190 时 224px 宽的侧栏整块都是斜面，
  // 看上去就是"外面一圈白边 + 里面一层不一样的"（用户原话：像两层玻璃）。
  // 收到 60 后边缘只有一圈发丝高光，里面是平的，才是一整块玻璃。
  const BASE = {
    aside: { floating: false, cornerRadius: 22, blurAmount: 0.05, zRadius: 70, refraction: 3.0, chromAberration: 0.09,
             edgeHighlight: 0.20, specular: 0.12, brightness: 0.02, shadowOpacity: 0, shadowSpread: 14 },
    pane: { floating: false, cornerRadius: 22, blurAmount: 0.05, zRadius: 70, refraction: 3.0, chromAberration: 0.10,
            edgeHighlight: 0.20, specular: 0.12, brightness: 0.02, shadowOpacity: 0, shadowSpread: 14 },
    // 统计条只有 56px 高：zRadius 一大整条都落在斜面上，会亮成一条白带
    stats: { floating: false, cornerRadius: 18, blurAmount: 0.07, zRadius: 16, refraction: 2.4, chromAberration: 0.05,
             edgeHighlight: 0.26, specular: 0.10, brightness: 0.02, shadowOpacity: 0, shadowSpread: 10 },
  };
  // 暗色：壁纸本身已经压暗（两张图烘焙好的），brightness 往下压会变成黑砖，
  // 往上加又会把面板洗白 —— 实测 bg 均值 62 时 brightness 0.0 最贴背景。
  const DARK = {
    aside: { brightness: 0.10, blurAmount: 0.12, shadowOpacity: 0 },
    pane: { brightness: 0.08, blurAmount: 0.11, shadowOpacity: 0 },
    stats: { brightness: 0.06, blurAmount: 0.18, zRadius: 14, edgeHighlight: 0.24, specular: 0.10,
             shadowOpacity: 0 },
  };
  const NAV_DESKTOP = { cornerRadius: 12, zRadius: 14, blurAmount: 0, chromAberration: 0.18, refraction: 1.15,
                        edgeHighlight: 0.20, shadowOpacity: 0, tintStrength: 0.22, brightness: 0.10 };
  const NAV_TOUCH = { cornerRadius: 12, zRadius: 12, blurAmount: 0, chromAberration: 0.30, refraction: 1.4,
                      edgeHighlight: 0.28, shadowOpacity: 0, tintStrength: 0.12, brightness: 0.14 };
  let navMode = null;

  const setCfg = (el, obj) => {
    if (!el) return;
    el.dataset.config = JSON.stringify(obj);
    el.configCacheKey = null;
  };
  const clearLayer = (el) => {
    if (!el) return;
    el.style.width = "0px"; el.style.height = "0px";
    el.style.left = "0px"; el.style.top = "0px";
    el.style.transform = ""; el.style.clipPath = "inset(0px)";
  };
  const rectOf = (el) => {
    const r = el.getBoundingClientRect();
    return { left: r.left, top: r.top, width: r.width, height: r.height };
  };
  const place = (el, r, useTransform) => {
    if (!el) return;
    if (!r || r.width < 1 || r.height < 1) { clearLayer(el); return; }
    el.style.width = r.width + "px";
    el.style.height = r.height + "px";
    if (useTransform) {
      el.style.left = "0px"; el.style.top = "0px";
      el.style.transform = `translate(${r.left}px,${r.top}px)`;
    } else {
      // 大框只能用 left/top：transform 会让采样区域与绘制位置错位
      el.style.left = r.left + "px"; el.style.top = r.top + "px";
      el.style.transform = "";
    }
    el.style.clipPath = "inset(0px)"; // 裁掉库为投影外扩的 20px
  };

  function ensureNavConfig(touch) {
    if (!L.nav) return;
    const mode = touch ? "touch" : "desktop";
    if (mode === navMode) return;
    navMode = mode;
    setCfg(L.nav, touch ? NAV_TOUCH : NAV_DESKTOP);
    window.__liquidGlass?.markChanged?.();
  }

  const visiblePanes = () => {
    let list = [...document.querySelectorAll(".pane")].filter((el) => el.offsetWidth > 1 && el.offsetHeight > 1);
    // 登录页没有 .pane，只有一张 .card：同样套一颗透镜（页面不滚动，画布跟得上）
    if (!list.length) list = [...document.querySelectorAll(".card")].filter((el) => el.offsetWidth > 1 && el.offsetHeight > 1);
    return list;
  };

  function applyThemeCfg(theme) {
    const dark = theme === "dark";
    const cfg = (base, patch) => ({ ...base, ...(dark ? patch : {}) });
    setCfg(L.aside, cfg(BASE.aside, DARK.aside));
    setCfg(L.pane1, cfg(BASE.pane, DARK.pane));
    setCfg(L.pane2, cfg(BASE.pane, DARK.pane));
    setCfg(L.stats, cfg(BASE.stats, DARK.stats));
    navMode = null;
    ensureNavConfig(touchLayout());
    // 背景只由 HTML 固定引用；主题切换仅调整滤镜和玻璃材质，不再二次替换壁纸。
    window.__liquidGlass?.markChanged?.();
    // 背景 filter / tint 是 .18s 过渡，玻璃采样是"调用那一刻的快照"：主题刚切时
    // 采到的是过渡前的一帧，会显得玻璃"卡住没变"。等过渡真正结束再补一次重绘，
    // filter 没变化时不会有 transitionend，用定时器兜底。
    const stageBg = document.querySelector(".stage-bg");
    if (stageBg && window.__liquidGlass) {
      let done = false;
      const resync = () => {
        if (done) return;
        done = true;
        window.__liquidGlass.markChanged?.();
      };
      stageBg.addEventListener("transitionend", resync, { once: true });
      setTimeout(resync, 300);
    }
  }

  function syncGlass(animate = false) {
    const aside = document.querySelector("aside");
    const touch = touchLayout();
    ensureNavConfig(touch);
    const navBtn = document.querySelector("nav button.on");
    const panes = visiblePanes();

    place(L.aside, aside && rectOf(aside));
    if (touch && aside) {
      // 控制台手机：整页滚动，固定画布套不上内容面板 → 面板不做 GL，只留侧栏底板
      clearLayer(L.pane1); clearLayer(L.pane2); clearLayer(L.stats);
    } else {
      place(L.pane1, panes[0] && rectOf(panes[0]));
      place(L.pane2, panes[1] && rectOf(panes[1]));
      place(L.stats, touch ? null : (document.querySelector(".stats") && rectOf(document.querySelector(".stats"))));
    }
    // 控制台不注册按钮透镜（一屏好几个主按钮，挑一颗会像残影）；
    // 登录页那颗提交按钮用 data-glass-button 单独指定。
    const btn = document.querySelector("[data-glass-button]");
    place(L.button, btn && rectOf(btn));
    if (navBtn) {
      if (L.nav) L.nav.style.transition = animate ? "transform .35s cubic-bezier(.65,0,.35,1)" : "none";
      place(L.nav, rectOf(navBtn), true);
      if (!animate && L.nav) { void L.nav.offsetHeight; L.nav.style.transition = ""; }
    } else clearLayer(L.nav);
    window.__liquidGlass?.markChanged?.();
  }
  window.syncLiquidGlass = syncGlass;

  // 主题由页面自己的 applyTheme 改 data-theme，这里只负责跟着换材质
  new MutationObserver(() => applyThemeCfg(document.documentElement.dataset.theme || "light"))
    .observe(document.documentElement, { attributes: true, attributeFilter: ["data-theme"] });

  if (document.fonts?.ready) await document.fonts.ready;
  applyThemeCfg(document.documentElement.dataset.theme || "light");
  // 必须在 init 之前同步定位：否则库按默认 40×40 建画布，左上角留一块小玻璃
  syncGlass(false);
  requestAnimationFrame(() => requestAnimationFrame(() => syncGlass(false)));
  window.__liquidGlass = await LiquidGlass.init({ root, glassElements: layerEls });
  syncGlass(false);

  new ResizeObserver(() => syncGlass(false)).observe(document.body);
  window.addEventListener("resize", () => syncGlass(false));
  document.addEventListener("animationend", (e) => {
    if (e.target.classList?.contains("pane") || e.target.classList?.contains("stack")) syncGlass(false);
  });
  window.addEventListener("load", () => syncGlass(false));

  // 面板内部动态加行/刷新列表时 body 尺寸不变：盯 main 子树，rAF 合帧，
  // 动画没跑完先等它结束（中途的矩形不是终值）。
  const mainEl = document.querySelector("main");
  if (mainEl) {
    let raf = 0;
    const onContent = () => {
      if (raf) return;
      raf = requestAnimationFrame(() => {
        raf = 0;
        if (touchLayout()) return;
        const panes = visiblePanes();
        const running = panes.flatMap((p) => p.getAnimations().filter((a) => a.playState === "running"));
        if (running.length) { Promise.all(running.map((a) => a.finished.catch(() => {}))).then(() => syncGlass(false)); return; }
        syncGlass(false);
      });
    };
    new MutationObserver(onContent).observe(mainEl, { childList: true, subtree: true, characterData: true });
    mainEl.addEventListener("scroll", onContent, { passive: true, capture: true });
  }
  // 触屏整页滚动：aside 底板会跟着走，画布是 fixed 的，不同步就会留在原地
  let scrollRaf = 0;
  window.addEventListener("scroll", () => {
    if (!touchLayout() || scrollRaf) return;
    scrollRaf = requestAnimationFrame(() => { scrollRaf = 0; syncGlass(false); });
  }, { passive: true });
  document.querySelector("nav")?.addEventListener("scroll", () => {
    if (scrollRaf) return;
    scrollRaf = requestAnimationFrame(() => { scrollRaf = 0; syncGlass(false); });
  }, { passive: true });
}
