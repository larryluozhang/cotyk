# brand/overrides/

确需人工微调的图标变体放这里（常见：tray 单色 icon、小尺寸像素级修边）。

规则：
- 文件名即变体名，如 `tray.png`、`icon_16x16.png`。
- 生成脚本遇到同名 override 时优先使用，不再从主源重采样。
- override 也必须入库；禁止把微调后的文件只留在 `packaging/`。
