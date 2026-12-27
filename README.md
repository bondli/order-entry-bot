# order-entry-bot

线下门店订单自动录入伯俊智能 POS 客户端。

## 1. 项目目标

给定一份类似 `docs/orders.xlsx` 的订单明细表，在 Windows 电脑上自动操作已经打开并停留在收银页面的 `伯俊智能POS` 客户端，逐单完成：

1. 根据订单号前 8 位选择单据日期：OCR 识别下拉列表中的日期并直接点击目标日期，目标不在列表中则点击最早可选日期，选后回读校验。
2. 将商品 条码 逐个录入并回车，OCR 校验商品列表（条码齐全、数量正确）。
3. 对数量大于 1 的商品默认重复录入同一 条码 累加数量。
4. 全选商品后设置订单总金额为 Excel 中的订单实收。
5. 收银并按业务规则触发小票打印。

## 2. 技术方案

当前实现只保留正式录单路径，自动化统一通过视觉识别和键鼠模拟完成。

核心技术栈：

- `Python 3.11+`
- `Tkinter`：桌面 UI。
- `openpyxl`：读取订单 Excel、写结果表。
- `pyautogui`：控制鼠标、键盘、快捷键。
- `opencv-python` / `numpy`：识别 POS 界面按钮、输入框等视觉节点。
- `rapidocr-onnxruntime`：OCR 识别日期下拉列表和日期显示，确保单据日期选择正确。
- `pyperclip`：通过剪贴板粘贴条码、日期、金额。
- `Pillow`：截图与失败留痕。
- `PyInstaller`：在 Windows 上打包 exe。

## 3. 订单 Excel 结构

字段：

| 字段 | 说明 |
| --- | --- |
| 订单号 | 每个订单第一行有值，后续商品行为空时继承上一行订单号 |
| 订单实收 | 作为总额折扣弹窗中“特价”的订单总金额 |
| 商品总数 | 用于校验，不直接参与 POS 输入 |
| 支付方式 | 暂不使用，预览核对 |
| 条码 | 需要输入到 POS 条码输入区域 |
| 数量 | 商品数量，数量为 1 时保持 POS 默认值；大于 1 时默认重复录入同一 条码累加数量 |
| 尺码/颜色 | 预览和人工排查 |
| 商品实收 | 预览和人工排查；0 元订单常填成 `---`，会被按“无值”处理，不会导致整表解析失败 |
| 录单状态（可选列） | 断点续传用。标为 `成功` 的订单在重新上传时会自动跳过；列不存在时行为不变 |

订单日期规则：

- Excel 没有单独日期列。
- 使用 `订单号` 前 8 位作为订单日期。
- 例如 `20260706004` 对应 `2026-07-06`。

断点续传（重新上传时自动跳过已成功的订单）：

- 权威记录在 `outputs/entry_status.json`（每完成一单立即落盘），订单 Excel 的
  `录单状态` 列是人工可读的镜像，批次结束后回写。
- 只有 `成功` 会被跳过。`失败` / `条码查不到` / `跳过` 的订单仍会重新进入队列，
  **需要人工先核对 POS 里没有残留单据**，避免重复开单。
- Excel 正被打开导致状态列回写失败时，只提示不报错，续传依然以 json 为准。

## 4. POS 操作流程

正式录单前：

1. 打开 `伯俊智能POS`。
2. 登录账号。
3. 进入并停留在收银页面。
4. 默认是**同屏并排**：本软件启动后会自动贴靠到 POS 窗口的右侧（两者在同一块显示器上，POS 完整可见、不被本软件遮挡）。POS 保持原来的窗口大小即可，程序不会移动/缩放 POS。旧的多显示器用法仍然可用（把 `window_layout` 设为 `off`）。

每个订单：

1. 打开`单据日期`下拉框；OCR 识别下拉列表中的日期，目标日期存在则直接点击目标日期，不存在则点击最早/最新可选日期；下拉的“最新可选日期”和“项数”优先按实测值推算（不再用系统日期 + 硬编码项数），选后回读日期显示校验，不一致立即终止。
2. 逐个录入商品条码，并回车加入商品列表；`item_lookup_wait_seconds`（默认 3 秒，最小 2.5 秒）内未新增商品则终止。新增判定只采信真正有证明力的信号：右下角总数量递增、新条码出现在表格、商品表格区域（不含顶部日期/时间）的画面签名变化、以及“回车前列表为空、现在商品行模板出现”。重复录入同一条码时不会把“条码已在列表里”当作新增成功。
3. **条码在 POS 中查不到**（回车后未加入待售列表，或 POS 提示“商品不存在”）时：跳过该订单、按 `全选 + Delete` 清空购物车，然后继续下一单，不中止整批。
4. 商品数量为 1 时不修改；数量大于 1 时默认重复录入同一 条码，让 POS 自动累加数量。
5. OCR 校验商品列表：每个条码都在列表中、每行数量与 Excel 一致、右下角总数量与订单合计一致，任一不符立即终止。
6. 全选商品。
7. 按 `F9` 打开改总额逻辑；多商品订单先确认批量改折扣提示框。
8. 在改折扣弹框中选择 `特价`（每单重新取当前窗口的 radio 参考位置，点击前先判断是否已选中，点击后用像素 + OCR 双信号确认，避免重复点击把已选中的点掉），输入 Excel 的 `订单实收`，点击确定。填入金额依次尝试“自动聚焦直接输入 → OCR 定位输入框后输入 → 键盘 Tab 循环填充”三条路径，任一条通过金额强校验即成功。
9. **改完总额后的校验**：点确定后直接轮询收银底部的金额小区域（紧凑 OCR）：读到期望金额立刻通过，金额还没刷新就隔 0.1 秒再读，最多等 3 秒。不再先对整块弹框 OCR 判断是否关闭、不再等 `order_total_amount` 模板超时 2 秒；“确定”按钮的模板兜底也只等 0.8 秒（旧实现是 10 秒）。金额命中时还会用 `discount_confirm` 单模板快速确认折扣弹框已关闭（防止订单原价恰好等于目标金额时，把弹框背后的旧金额当成改价成功），模板若不可靠则由 OCR 兜底。
10. 按 `F5` 前校验商品存在（单次快速模板匹配；金额已在改价步骤强校验，默认不重复校验）。
11. 按 `F5` 收银；VIP 绑定页面优先模板识别后按 `ESC` 取消，未识别到时按原策略兜底；等待后第一次回车提交订单。
12. 非 0 元订单等待后第二次回车触发打印。随后**轮询** Windows「打印输出另存为」等窗口标题（以及旧版 `print_dialog` 模板）最多 5 秒，出现后按 `ESC` 并确认对话框消失；不再固定等 1.5 秒就盲按 `ESC`。
13. 取消打印框后，轮询等待 POS 回到「空白收银页」（必备节点全部识别到，默认最多 8 秒）。等待超时会以**当前订单失败**中止并提示人工核对，避免把尚未确认完成的订单记成成功。
14. 下一单开始前重新校验收银页面关键节点：一次截图匹配全部必需模板并轮询等待页面就绪（默认最多 6 秒），不再因为上一单的界面切换/重绘瞬时而误报「未停留在收银页面」。

## 5. 同屏并排布局（默认）与多显示器

从本版本开始，默认布局是「**POS 在左完整显示，本软件贴靠在它右侧**」，两者在同一块显示器上：

- 程序按与 POS 驱动一致的标题规则找到可见、未最小化的 `伯俊智能POS` 窗口，读取它所在显示器的**工作区**（不含任务栏），把本软件窗口放到 POS 右边剩余空间里（`window_layout=right_of_pos`）。
- **不会移动/缩放 POS 窗口**（视觉模板按像素采集，POS 尺寸变了模板就会失配）。本软件窗口不与 POS 重叠、不超出工作区；Windows 标题栏/边框的额外厚度会从宽高里扣掉，保证外框也合规。
- 右侧空间不足（默认至少需要 `window_layout_min_width_px=640`，且工作区够高）时**不会强行盖住 POS**：启动时日志提示，点「开始录单」会弹窗要求先把 POS 调窄或左移，再把本软件贴靠过去。
- 窗口宽度小于 900px（例如非 4K 显示器上 POS 占掉左侧大半）时界面会自动切换**紧凑布局**：头部按钮换到标题下方一行、操作按钮折成两行，640px 宽也能完整显示和操作。
- 右上角新增「**⇥ 贴靠 POS 右侧**」按钮，随时可手动重新贴靠（POS 移动/调整后点一下即可）；启动后和每次点「开始录单」时也会自动贴靠。
- 预览弹窗会限制在本软件窗口范围内，避免同屏时盖住 POS。
- 「模板截取」现在只截 POS 自己的窗口矩形（旧版会截整块显示器）；截取前会临时隐藏模板工具，避免把本软件截进模板。

两种布局都支持：程序始终只截取 POS 窗口区域做模板/OCR，坐标兜底以 POS 窗口左上角为基准，支持显示器在左侧时的负坐标。多显示器用户可以把 `config/local.json` 里的 `window_layout` 设为 `off` 恢复旧的不自动移动窗口的行为。

相关配置（`config/local.json` 顶层）：

| 配置 | 默认 | 说明 |
| --- | --- | --- |
| `window_layout` | `"right_of_pos"` | `"right_of_pos"` = 自动贴靠 POS 右侧；`"off"` = 不自动移动窗口 |
| `window_layout_gap_px` | `12` | 本软件与 POS 窗口之间的间隙（物理像素） |
| `window_layout_margin_px` | `8` | 与显示器工作区边缘的留白（物理像素） |
| `window_layout_min_width_px` | `640` | 贴靠后本软件窗口的最小宽度；空间不足时提示而不覆盖 POS |
| `window_layout_min_height_px` | `720` | 贴靠后本软件窗口的最小高度 |

通用注意事项：

- 模板像素大小取决于 Windows **显示缩放比例（DPI）**，而不是 POS 窗口尺寸：同一台电脑把 POS 窗口拉大/调小（只要控件没被裁掉）界面元素像素尺寸不变，模板仍能匹配。换电脑、改 Windows 缩放后也**不需要重截模板**——见 5.1 的 DPI 自适应。
- POS 窗口不要被其它窗口遮挡。
- POS 不建议跨两个屏幕显示。

### 5.1 跨电脑 / 不同分辨率与缩放：模板 DPI 自适应

模板是像素级比对的。实测发现伯俊 POS 界面按 Windows 显示缩放（DPI）等比渲染，而不是跟着 POS 窗口大小缩放（把窗口缩小只是把右侧控件裁掉；放大只是多出空白/表格拉伸）。因此程序这样做：

- 运行时读取 POS 窗口当前 DPI（`GetDpiForWindow`，96=100%、120=125%、144=150%、192=200%…），再用「当前 DPI / 模板采集时 DPI」等比缩放模板后匹配。例：模板在 200% 缩放的电脑上截取，现在换到 150% 的电脑 → 模板缩放 0.75。
- 「模板截取」保存模板时会把采集 DPI 与窗口尺寸记录到用户模板目录的 `metadata.json`（和模板图片同目录）。之后只要带着这套模板（包括 metadata.json），在任何 DPI 的电脑上都能直接用。
- 升级前采集的旧模板没有 metadata：程序会在收银页面自动对常见缩放档位（100/125/150/175/200/225/250/300/350%）逐一试探匹配，取匹配度最高且达到阈值的档位作为这套旧模板的采集 DPI，写入 `legacy_reference_dpi`。校准成功后不需要重新截取。
- 两台电脑：每台电脑 `C:\Users\<用户名>\OrderEntryBot\templates` 里各自保留现有模板即可（升级后各自自动校准）；也可以把整个 `templates` 文件夹（含 `metadata.json`）拷到另一台电脑共用。
- 仓库自带视频模板的基准是 192 DPI（2880×1800 = 1440×900 逻辑分辨率 @200%），可在 `config/local.json` 的 `pos.template_reference_dpi` 覆盖；单个模板可在 `pos.templates.<name>.reference_dpi` 覆盖。若 POS 自身有非 DPI 的缩放/放大设置、或手动按比例改过模板，可用这两个配置指正。
- 相关开关：`pos.template_scaling_enabled`（默认 `true`）、`pos.template_scale_discovery`（旧模板自动校准，默认 `true`）、`pos.template_scale_min/max`（允许的缩放比例范围，默认 0.35~2.5）。

注意：把 POS 窗口调得**小于界面内容所需尺寸**时，右侧的「收银/总额折扣」等控件会被裁掉，此时任何缩放都识别不到——请把窗口调大到能完整显示控件。

模板目录：`assets/templates/`。

可从参考视频自动生成初版模板候选：

```bash
python scripts/extract_video_templates.py
```

生成后可查看 `assets/templates/template_preview.jpg`，并参考 `assets/templates/video_template_metadata.json` 中的来源视频、时间点和裁剪区域。视频模板受录屏压缩和分辨率影响，正式录单前仍建议按 5.1 的 DPI 自适应在目标电脑上复核；必要时对个别模板用「模板截取」重新截一次。

## 6. 项目结构

```text
order_entry_bot/
  app.py                  # Tkinter 桌面 UI
  cli.py                  # 命令行入口
  config.py               # 自动化配置、模板、快捷键、POS窗口内相对坐标
  driver_factory.py       # 根据配置创建 POS 驱动
  excel_reader.py          # Excel 读取和校验
  ocr.py                   # RapidOCR 日期文本识别
  models.py                # Order / OrderItem / OrderResult
  pos_driver/
    base.py                # POS 操作接口
    visual_driver.py       # pyautogui + opencv 真实 POS 驱动
  vision.py                # 多屏截图和模板匹配工具
  window_layout.py         # 同屏并排布局：找 POS 窗口、算右侧位置（不移动 POS）
  template_metadata.py     # 用户模板采集 DPI 元数据（metadata.json）与旧模板校准记录
  workflow.py              # 订单录入主流程
  logger.py                # logs/YYYY-MM-DD.txt 日志
  result_writer.py         # 结果 Excel
  screenshots.py           # 失败截图
assets/templates/          # POS 视觉模板
scripts/build_windows.ps1  # Windows 打包脚本
scripts/extract_video_templates.py  # 从参考视频生成模板候选
run_app.py                 # PyInstaller GUI 入口
```

## 7. 本地运行

安装依赖：

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

Windows PowerShell：

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
```

预览订单：

```bash
python -m order_entry_bot.cli preview docs/orders.xlsx
```

启动桌面 UI：

```bash
python run_app.py
```

生成默认配置：

```bash
python -m order_entry_bot.cli save-config config/local.json
```

GUI 启动录单时会自动加载 `config/local.json`（存在才使用）；命令行真实录单可通过 `--config` 指定其他配置路径。

命令行真实录单：

```powershell
python -m order_entry_bot.cli run docs\orders.xlsx --output-dir outputs
```

注意：真实录单命令会操作 POS，请确认 POS 已经停留在收银页面。

## 8. 日志和结果

- 调试日志：`logs/YYYY-MM-DD.txt`
- 结果表：`outputs/result.xlsx`
- 录单状态（断点续传权威记录）：`outputs/entry_status.json`
- 失败截图：`outputs/screenshots/`

## 9. Windows 打包

在 Windows PowerShell 中运行：

```powershell
.\scripts\build_windows.ps1
```

打包产物默认在：

```text
dist\OrderEntryBot\OrderEntryBot.exe
```

第一次打包后，请在目标 Windows 机器上用测试订单完整验证：

- Excel 解析正确。
- POS 窗口识别正确。
- POS 窗口区域（同屏并排时在左侧）截图正确；本软件自动贴靠右侧且不盖住 POS。
- 日期下拉选择正确，超出可选范围时能选择最早可用日期。
- 条码录入正确，条码 错误或接口查询失败时能及时终止并截图。
- 数量大于 1 时能通过重复录入同一 条码累加数量。
- 商品列表 OCR 校验能识别所有条码、逐行数量单元格和右下角总数量。
- 全选商品成功。
- 多商品订单能确认批量改折扣提示框。
- 总额折扣选择特价并改价成功。
- 下单前商品存在校验通过，OCR 金额校验能识别金额数字并正确比对订单实收。
- 收银、ESC 取消 VIP 绑定、提交订单成功。
- 非 0 元订单触发打印并按 ESC 取消打印框。
- 失败时生成日志、结果表和截图。

## 10. 详细文档

- `docs/软件设计文档.md`
- `docs/软件使用说明文档.md`
- `assets/templates/README.md`
