# POS 视觉模板说明

本目录存放 `伯俊智能POS` 视觉自动化所需的 OpenCV 模板图片。当前这套 15 张模板是 2026-12-21 在实机 POS（窗口 1800×1174，Windows 缩放 150% / 144 DPI）上用程序自带的「模板截取」工具逐张截取的，已替代早期由 `scripts/extract_video_templates.py` 从录屏提取的初版视频模板。

模板裁剪原则：**只截稳定内容**。日期数字、订单金额、商品条码/品名、输入框内容等随业务变化的区域一律排除在模板外，否则模板会在日期变化、订单金额变化时失效。

## 采集元数据

- `metadata.json`：每张模板的采集 DPI、窗口宽高和截取时间（`reference_dpi=144`），运行时驱动会据此按当前窗口 DPI 自动缩放模板。
- `video_template_metadata.json`：旧版视频模板的历史来源信息，仅留作参考，已不对应当前这批 PNG。

如需重新截取（换缩放比例 / 主题 / 布局），直接运行程序 →「✂ 模板截取」→ 逐张框选保存；
模板和 metadata.json 会写入用户模板目录，运行时优先于这里的仓库自带模板。

## 当前模板

| 文件名 | 用途 |
| --- | --- |
| `date_label.png` | 单据日期标签（不含日期数字），OCR 日期选择的定位锚点 |
| `barcode_input.png` | 左下角“商品搜索”条码/SKU 输入框 |
| `select_all.png` | 待售商品表格表头全选 checkbox（38×42，仅复选框） |
| `item_list_row.png` | 首行结算类型单元格（`----无----`），用于商品录入后校验；空列表时不匹配 |
| `order_total_amount.png` | 右下角“总数量/原金额”标签（不含数字），下单前金额 OCR 区域锚点 |
| `total_discount.png` | 底部总额折扣/F9 区域 |
| `batch_discount_dialog.png` | 多商品批量改折扣提示文本“您选择了多行明细”，用于门控确定按钮点击 |
| `batch_discount_confirm.png` | 多商品批量改折扣提示框确定按钮 |
| `special_price_radio.png` | 改折扣弹框中的第二个 radio：特价 |
| `discount_value_input.png` | 特价金额输入框（空状态） |
| `discount_confirm.png` | 改折扣弹框中的确定按钮 |
| `checkout.png` | 右下角“收银/F5”文本（不含数量金额数字） |
| `member_cancel.png` | VIP 绑定页面取消按钮候选；当前流程优先按 `ESC` |
| `cashier_confirm.png` | 收银弹窗标题栏；当前流程优先按 `Enter` |
| `print_dialog.png` | 收银付款面板“重付”按钮（付款完成状态）；开启自动打印时 Windows 打印框另行检测 |

## 实机复核重点

视频模板会受录屏压缩、分辨率、Windows 缩放、POS 主题和外接屏布局影响。正式录单前建议在目标 Windows 机器、目标缩放比例、POS 外接屏全屏状态下重点复核：

1. `date_label.png`：能否稳定点击单据日期并打开下拉框。
2. `item_list_row.png`：商品录入后能否识别到待售列表新增商品（空列表时应不匹配）。
3. `batch_discount_dialog.png` + `batch_discount_confirm.png`：多商品订单按 `F9` 后能否检测到提示文本并点击确定。
4. `order_total_amount.png`：能否作为金额 OCR 区域的定位锚点。
5. `print_dialog.png`：本仓库视频未录到真实 Windows 打印框，当前模板是收银付款面板的“重付”按钮；如果实机流程会弹出 Windows 打印框，建议补截打印框标题栏替换。

如果模板不稳定，请在目标 POS 界面截更小、更清晰、背景变化更少的区域替换对应 PNG，注意避开日期、金额、条码等随业务变化的内容。
