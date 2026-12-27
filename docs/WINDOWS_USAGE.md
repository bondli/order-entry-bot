# Windows 使用和打包指南

这份文档用于把项目移动到 Windows 电脑后安装依赖、校准视觉模板、连接伯俊智能POS、运行自动录单工具，并最终打包成 `.exe`。

## 1. 安装 Python

推荐安装 Python `3.11` 或 `3.12`。

下载地址：

```text
https://www.python.org/downloads/windows/
```

安装时请勾选：

```text
Add python.exe to PATH
```

安装完成后，在 PowerShell 中检查：

```powershell
python --version
py --version
```

## 2. 创建虚拟环境并安装依赖

进入项目目录，例如：

```powershell
cd D:\order-entry-bot
```

创建虚拟环境：

```powershell
py -3.11 -m venv .venv
```

激活虚拟环境：

```powershell
.\.venv\Scripts\Activate.ps1
```

如果 PowerShell 提示脚本执行策略不允许，先执行：

```powershell
Set-ExecutionPolicy -Scope CurrentUser RemoteSigned
```

安装依赖：

```powershell
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
```

主要依赖说明：

| 依赖 | 用途 |
| --- | --- |
| `openpyxl` | 读取订单 Excel、写结果 Excel |
| `pyautogui` | 控制鼠标、键盘、快捷键 |
| `opencv-python` | 识别 POS 界面按钮和输入框 |
| `numpy` | OpenCV 图像处理依赖 |
| `pyperclip` | 使用剪贴板粘贴条码、日期、金额 |
| `pillow` | 多屏截图和图像处理 |
| `rapidocr-onnxruntime` | OCR 识别日期下拉列表和日期显示，确保单据日期选对 |

## 3. 验证 Excel 是否能读取

先运行订单预览：

```powershell
python -m order_entry_bot.cli preview docs\orders.xlsx
```

如果正常，会看到类似：

```text
订单数: 4
商品行数: 7
- 20260706004 2026-07-06 实收=243.00 商品=2
```

这一步只读取 Excel，不会操作 POS。

## 4. POS 窗口与同屏并排准备

默认摆放（同一块显示器）：

- `伯俊智能POS` 完整显示在左侧，保持你需要的窗口大小（程序不会移动/缩放它）。
- 自动录单助手启动后会自动贴靠到 POS 窗口右侧；右上角有「⇥ 贴靠 POS 右侧」可随时重新贴靠。
- 右侧至少留出 `window_layout_min_width_px`（默认 640）像素宽的空间；不够时程序会提示，不会覆盖 POS。窗口宽度不足 900px 时界面自动切换紧凑布局（头部按钮换行、操作按钮折成两行）。旧的多显示器用法仍然支持（POS 在哪个显示器，本软件就贴到那个显示器的 POS 右侧；或把 `window_layout` 设为 `off` 关闭自动移动窗口）。

准备步骤：

1. 打开 `伯俊智能POS`。
2. 登录。
3. 进入收银页面。
4. 调整 POS 窗口到平时使用的大小并放在左侧。
5. 不要让 POS 窗口跨两个屏幕。
6. Windows 显示缩放可以不同（100%/125%/150%/200%…）：模板会按 DPI 自动缩放，无需重截（见第 5 节）；只要 POS 窗口足够大能完整显示控件即可。

程序会定位 POS 窗口，并只在 POS 窗口区域内截图和模板匹配，因此支持外接屏在主屏左侧时出现的负坐标。

## 5. 准备视觉模板

模板目录：

```text
assets\templates\
```

当前仓库已根据 `docs\1订单1商品.mp4` 和 `docs\1订单2商品.mp4` 自动生成一批初版候选模板。可重新执行：

```powershell
python scripts\extract_video_templates.py
```

生成后查看 `assets\templates\template_preview.jpg` 和 `assets\templates\video_template_metadata.json`。视频模板会受录屏压缩、分辨率和缩放影响（分辨率来自 2880×1800 录屏，基准 192 DPI ≈ 1440×900@200%），正式录单前建议在目标 Windows 电脑上复核；必要时用界面里的「模板截取」重新截取以下小图（截取会自动记录采集 DPI）：

| 文件名 | 截图内容 |
| --- | --- |
| `date_label.png` | 单据日期标签或日期下拉控件附近区域 |
| `barcode_input.png` | 左下角“商品搜索”条码 输入框 |
| `select_all.png` | 商品列表左上角全选控件 |
| `item_list_row.png` | 待售商品列表商品行，用于录入后校验 |
| `order_total_amount.png` | 订单金额区域，用于下单前校验辅助 |
| `total_discount.png` | 总额折扣按钮 |
| `batch_discount_confirm.png` | 多商品批量改折扣提示框“确定”按钮 |
| `special_price_radio.png` | 总额折扣弹窗中的特价选项 |
| `discount_value_input.png` | 总额折扣弹窗中的金额输入框 |
| `discount_confirm.png` | 总额折扣弹窗中的确定按钮 |
| `checkout.png` | 收银按钮 |
| `member_cancel.png` | 会员弹窗取消按钮候选；当前流程优先按 `ESC` |
| `cashier_confirm.png` | 收银确认弹窗候选；当前流程优先按 `Enter` |
| `print_dialog.png` | Windows 打印框候选；当前流程优先按 `ESC` |

模板建议只截按钮或输入框关键区域，不要截整屏。

### 5.1 DPI 自适应（换电脑 / 改缩放 / 改窗口大小）

- 模板截取会把采集时的 DPI 与窗口尺寸写入模板目录的 `metadata.json`。运行时读取 POS 窗口当前 DPI，按「当前 DPI / 采集 DPI」等比缩放模板后匹配（例：200% 时截的模板用到 150% 的电脑 → ×0.75）。
- 升级前采集的旧模板没有 metadata：首次在收银页会自动对常见缩放档位试探匹配，推算采集 DPI 写入 `legacy_reference_dpi`；成功后不用重截。
- 两台电脑：各自保留 `C:\Users\<用户名>\OrderEntryBot\templates` 的模板即可（各自校准），或把整个文件夹（含 `metadata.json`）拷到另一台共用。
- 只要 POS 窗口没有被缩到把右侧按钮裁掉，改窗口大小不影响模板像素尺寸（界面是按 Windows DPI 等比渲染，而不是按窗口缩放）。
- 配置覆盖：`pos.template_reference_dpi`（全局）、`pos.templates.<name>.reference_dpi`（单个模板）；开关 `pos.template_scaling_enabled`、`pos.template_scale_discovery`。

## 6. 启动桌面工具

运行：

```powershell
python run_app.py
```

界面中建议按以下顺序操作：

1. 确认顶部状态显示 `客户端已连接`。
2. 选择订单 Excel。
3. 点击 `预览订单`，核对订单和商品明细。
4. 确认本软件已经贴靠在 POS 右侧、没有遮住 POS（如 POS 移动过，点「⇥ 贴靠 POS 右侧」）。
5. 点击 `开始录单`（开始前会自动再贴靠一次；空间不足会提示而不会启动）。
6. 观察下方进度和运行日志。

注意：点击开始后会真实操作 POS，请勿移动鼠标或操作键盘干扰流程。

## 7. 命令行真实运行

确认伯俊 POS 已登录并停留在收银页面后，可以运行：

```powershell
python -m order_entry_bot.cli run docs\orders.xlsx --output-dir outputs
```

注意：这条命令会真实操作 POS。

第一次真实运行建议只放一两单测试订单，确认流程稳定后再批量录入。

## 8. 打包成 exe

在 Windows PowerShell 中运行：

```powershell
.\scripts\build_windows.ps1
```

打包完成后，产物在：

```text
dist\OrderEntryBot\OrderEntryBot.exe
```

运行：

```text
dist\OrderEntryBot\OrderEntryBot.exe
```

## 9. 真实录单前检查清单

运行正式录单前，请确认：

- 伯俊智能POS 已安装。
- 伯俊智能POS 可以正常登录。
- POS 已进入收银页面。
- POS 窗口足够大能完整显示全部控件（不是必须和截模板时一样大），且没有被其它窗口遮挡。
- 本软件自动贴靠在 POS 右侧，没有覆盖 POS。
- POS 未跨屏显示。
- Windows 缩放比例可以不同（模板按 DPI 自动缩放）。
- 用户模板在 `C:\Users\<用户名>\OrderEntryBot\templates`（含 `metadata.json`），或仓库自带模板已按 DPI 自适应。
- 测试订单 Excel 可以被程序读取。
- 日期下拉能 OCR 识别出日期列表，目标日期存在时正确点击，超出可选范围时选择最早可用日期，选后回读校验通过。
- 条码能正确录入，录入失败能及时终止并截图。
- 数量大于 1 的商品能通过重复录入同一 条码 累加数量。
- 商品列表 OCR 校验能识别所有条码、逐行数量单元格和右下角总数量，异常时能及时终止。
- 商品列表表头全选能成功。
- 多商品订单按 `F9` 后能确认批量改折扣提示框。
- 总额折扣弹窗能选择特价。
- 订单实收金额能正确输入。
- 下单前商品存在校验通过，OCR 金额校验能识别金额数字并正确比对订单实收。
- 收银流程正常，VIP 绑定页面能用 `ESC` 取消。
- 非 0 元订单会触发打印框并用 `ESC` 取消。
- 失败时能生成日志、结果表和截图。

## 10. 常见问题

### 提示无法贴靠 POS 右侧

- 确认 POS 没有最小化，标题含 `伯俊` / `BPOS`。
- 把 POS 窗口调窄或移到显示器左侧，给右边留出至少 `window_layout_min_width_px`（默认 640）像素。
- 再点「⇥ 贴靠 POS 右侧」；不想自动贴靠就在 `config/local.json` 里加 `"window_layout": "off"`。

### 无法激活虚拟环境

执行：

```powershell
Set-ExecutionPolicy -Scope CurrentUser RemoteSigned
```

然后重新执行：

```powershell
.\.venv\Scripts\Activate.ps1
```

### 找不到 POS 窗口

确认：

- 伯俊智能POS 已打开。
- POS 标题中包含 `伯俊`、`伯俊智能POS`、`伯俊智能BPOS` 或 `BPOS`。
- POS 没有最小化。
- 以同一个 Windows 用户运行 POS 和自动录单助手。

### 控件识别失败

确认：

- 模板文件在 `assets\templates\`。
- POS 窗口没有小到把控件裁掉；日志里没有「旧模板采集 DPI 自动校准失败」。
- 如 POS 自身有非 DPI 的缩放，配置 `pos.template_reference_dpi` 或单模板 `reference_dpi`。
- POS 页面没有被其他窗口遮挡。
- 必要时调低配置中的模板阈值。

### 点击位置不准

确认：

- POS 完整位于它所在的显示器，没有跨屏。
- 模板按 DPI 自动缩放；若 POS 自身有应用内缩放，检查 `reference_dpi` 配置。
- 显示器排列没有变化（会影响相对坐标兜底）。
- 坐标 fallback 是基于 POS 窗口区域配置的，不是基于笔记本主屏。
