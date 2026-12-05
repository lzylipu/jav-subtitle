"""本地补丁：把液态玻璃库的"双层边"改成一道发丝线。

上游 shader 在边缘同时画了三层东西：
  1. innerStroke —— 贴着边向内 1.5px 的第二条描边（"白边里面还有一条不一样的" 的元凶）
  2. rim —— 用 edge 变量铺开，面板越大铺得越宽（1160px 面板上是 40px 宽带）
  3. innerGlow —— 5px 内发光
再叠加 mask 在最后一像素的半透明，合成后看着就是两层玻璃。

改法：
  - innerStroke 去掉（只留一道边）
  - rim / innerGlow 收成 2.5px 发丝线
  - edge 的过渡宽度封顶 12px，别随面板尺寸线性放大
  - mask 最外 1.6px 渐隐，让边界交给 CSS 阴影，避免一条硬黑线

幂等：已打过就报错退出，不会二次叠加。
"""
from pathlib import Path

# 以脚本位置定位仓库根目录，任何机器上克隆下来都能直接跑
# Resolve the repo root from this file so the script runs on any machine
p = Path(__file__).resolve().parents[1] / 'app/static/liquidglass.js'
s = p.read_text(encoding='utf-8')
if 'hairline-patch' in s:
    raise SystemExit('已打过补丁，跳过')

pairs = [
    ("\tfloat innerStroke = smoothstep(-borderWidth - 1.0, -borderWidth, sdf)\n"
     "\t                  * (1.0 - smoothstep(-1.0, 0.0, sdf));",
     "\tfloat innerStroke = 0.0; // hairline-patch: 去掉第二条内描边"),

    ("\tfloat edge = smoothstep(maxD * 0.35, 0.0, inside);",
     "\tfloat edge = smoothstep(min(maxD * 0.35, 12.0), 0.0, inside); // hairline-patch: 过渡封顶 12px"),

    ("\tfloat rim = edge * u_edgeHL * 0.22;",
     "\tfloat rim = smoothstep(2.5, 0.0, inside) * u_edgeHL * 0.60; // hairline-patch"),

    ("\tfloat innerGlow = smoothstep(5.0, 0.0, -sdf) * u_edgeHL * 0.15;",
     "\tfloat innerGlow = smoothstep(3.0, 0.0, inside) * u_edgeHL * 0.10; // hairline-patch"),

    ("\tfloat mask = 1.0 - smoothstep(-1.5, 0.5, sdf);",
     "\tfloat mask = 1.0 - smoothstep(-1.5, 0.5, sdf);\n"
     "\tmask *= smoothstep(0.0, 1.6, -sdf); // hairline-patch: 最外 1.6px 渐隐"),
]
for old, new in pairs:
    assert old in s, old[:60]
    s = s.replace(old, new)
p.write_text(s, encoding='utf-8')
print('patched', p, len(s))
