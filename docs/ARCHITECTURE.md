# 系统实现逻辑图

这份文档解释当前代码的整体实现逻辑。主要源码位于：

```text
order_entry_bot/
```

当前版本只保留正式录单链路：通过 `pyautogui` 控制鼠标键盘，通过 `opencv-python` 做 POS 界面模板识别。

## 总览

```mermaid
flowchart TD
    User["操作员"] --> UI["桌面 UI\norder_entry_bot/app.py"]
    User --> CLI["命令行 CLI\norder_entry_bot/cli.py"]

    UI --> Reader["Excel 解析\nexcel_reader.py"]
    CLI --> Reader

    Reader --> Orders["订单模型\nmodels.py\nOrder / OrderItem"]
    Orders --> Workflow["录单工作流\nworkflow.py"]

    UI --> Workflow
    CLI --> Workflow

    Workflow --> Driver["视觉 POS 驱动\nvisual_driver.py"]
    Driver --> Vision["截图与模板匹配\nvision.py"]
    Driver --> Ocr["日期文本识别\nocr.py (RapidOCR)"]
    Driver --> POS["伯俊智能POS 客户端\n同屏并排(POS在左) / 多显示器"]

    Workflow --> Result["结果 Excel\nresult_writer.py"]
    Workflow --> Log["运行日志\nlogger.py"]
    Workflow --> Shot["失败截图\nscreenshots.py"]

    Build["Windows 打包脚本\nscripts/build_windows.ps1"] --> Exe["dist/OrderEntryBot/OrderEntryBot.exe"]
```

## 核心流程

```mermaid
sequenceDiagram
    participant Operator as 操作员
    participant UI as UI/CLI
    participant Reader as Excel Reader
    participant Workflow as Workflow
    participant Driver as Visual Driver
    participant Vision as OpenCV/PyAutoGUI
    participant POS as 伯俊智能POS
    participant Output as 日志/结果/截图

    Operator->>UI: 选择订单 Excel，点击预览
    UI->>Reader: 读取订单 Excel
    Reader-->>UI: 返回 Order 列表和导入摘要
    Operator->>UI: 核对后点击开始录单
    UI->>Workflow: 启动批量录单
    Workflow->>Driver: connect()
    Driver->>POS: 定位并激活 POS 窗口
    Workflow->>Driver: prepare_cashier()
    Driver->>Vision: 在 POS 窗口区域识别收银页节点
    Vision-->>Driver: 节点坐标/置信度

    loop 每个订单
        Workflow->>Driver: select_order_date(order)
        Driver->>POS: 打开单据日期下拉框
        Driver->>Ocr: OCR识别下拉日期列表
        Ocr-->>Driver: 日期候选及坐标
        Driver->>POS: 点击目标日期/最早可选日期
        Driver->>Ocr: 选后回读校验日期显示
        loop 每个商品
            Workflow->>Driver: enter_item(item)
            Driver->>POS: 粘贴条码并回车
            alt 数量为 1
                Driver->>POS: 保持默认数量
            else 数量大于 1（默认repeat_barcode策略）
                Driver->>POS: 重复录入同一条码累加数量
            end
        end
        Workflow->>Driver: verify_items(order)
        Driver->>Ocr: OCR商品列表/数量单元格/总数量
        Ocr-->>Driver: 条码与数量校验结果
        Workflow->>Driver: select_all_items()
        Driver->>POS: 全选商品
        Workflow->>Driver: change_order_total(order)
        Driver->>POS: F9 打开总额折扣，选择特价，输入订单实收
        Workflow->>Driver: checkout(order)
        Driver->>POS: F5前校验商品存在并OCR比对金额，F5 收银，取消会员，回车生成订单
        alt 订单实收为 0
            Driver-->>Workflow: 不触发打印
        else 订单实收非 0
            Driver->>POS: 等待 0.5s 后再次回车调取打印
        end
        Workflow->>Output: 写入 result.xlsx 和日志
    end
```

## 模块职责

| 模块 | 职责 |
| --- | --- |
| `order_entry_bot/app.py` | Tkinter 桌面界面，提供文件选择、弹窗预览、开始、暂停、继续、停止和进度日志 |
| `order_entry_bot/cli.py` | 命令行入口，支持 `preview`、`run`、`save-config` |
| `order_entry_bot/excel_reader.py` | 读取 Excel，按订单号分组商品行，校验字段和金额 |
| `order_entry_bot/models.py` | 定义订单、商品、结果、状态等数据结构 |
| `order_entry_bot/workflow.py` | 批量录单状态机，串联订单步骤、失败终止、批次统计 |
| `order_entry_bot/pos_driver/base.py` | POS 驱动接口定义和关键节点快照结构 |
| `order_entry_bot/pos_driver/visual_driver.py` | 基于 `pyautogui + opencv` 的真实 POS 自动化驱动 |
| `order_entry_bot/vision.py` | 多显示器截图、模板匹配、POS 窗口内坐标换算 |
| `order_entry_bot/window_layout.py` | 同屏并排布局：枚举顶层窗口、找 POS 窗口与其显示器工作区、计算本软件贴在 POS 右侧的位置（不移动 POS） |
| `order_entry_bot/template_metadata.py` | 用户模板采集元数据（`metadata.json`）：记录 `reference_dpi`/窗口尺寸；旧模板的 `legacy_reference_dpi` 自动校准结果 |
| `order_entry_bot/ocr.py` | RapidOCR 日期文本识别、日期解析、下拉候选选择 |
| `order_entry_bot/config.py` | 自动化配置、模板、快捷键、POS 窗口内相对坐标 |
| `order_entry_bot/result_writer.py` | 输出 `outputs/result.xlsx` |
| `order_entry_bot/logger.py` | 输出 `logs/YYYY-MM-DD.txt` |
| `order_entry_bot/screenshots.py` | 失败时截取整屏 |
| `scripts/build_windows.ps1` | Windows 下安装依赖并打包 `.exe` |

## 窗口布局：同屏并排（默认）

过去是「本软件在笔记本主屏、`伯俊智能POS` 在外接显示器全屏」。现在默认改为**同一块显示器上并排**：POS 完整显示在左侧，本软件贴在它右侧，两者不重叠。

```mermaid
flowchart LR
    Start["启动 / 点击开始录单 / 点击「贴靠 POS 右侧」"] --> Find["按标题找可见、未最小化的 POS 窗口"]
    Find --> Monitor["MonitorFromWindow → 该显示器的工作区（不含任务栏）"]
    Monitor --> Calc["compute_right_side_layout：x = POS右边 + gap，宽 = 右侧剩余宽度"]
    Calc -->|宽度 ≥ 最小宽度| Apply["Tk geometry 设置位置/大小；量出外框后扣掉标题栏/边框厚度"]
    Calc -->|空间不足| Warn["不覆盖 POS：日志/弹窗提示先调整 POS 窗口"]
    Apply --> Verify["验证实际外框不与 POS 重叠、不超出工作区"]
```

要点：

- 程序**不会移动或缩放 POS**；POS 窗口大小由用户决定（详见下一节 DPI 自适应）。
- 本软件窗口使用 POS 所在显示器的工作区，支持副屏/负坐标。
- `window_layout=off` 可恢复旧行为（不自动移动窗口）；多显示器用户也可用。
- 「模板截取」只截 POS 窗口矩形（不再截整块显示器），避免同屏时把本软件截进模板。

## POS 窗口内视觉策略

驱动只截取 `伯俊智能POS` 窗口矩形，不扫其它窗口，因此无论 POS 在主屏、扩展屏（可能负坐标）还是同屏并排，坐标换算都一致。

```mermaid
flowchart LR
    Start["启动录单"] --> FindWindow["按标题查找 POS 窗口"]
    FindWindow --> Rect["读取 POS 窗口矩形\nleft/top/width/height"]
    Rect --> Capture["只截取 POS 窗口区域"]
    Capture --> Match["OpenCV 模板匹配"]
    Match --> Found{"识别成功?"}
    Found -->|是| ClickGlobal["使用全局坐标点击\n支持负坐标"]
    Found -->|否| Fallback["按 POS 窗口内相对坐标兜底"]
    Fallback --> ClickGlobal
    ClickGlobal --> Log["记录节点、坐标、置信度"]
```

注意点：

- 外接显示器在主屏左侧时，POS 窗口 `left` 可能是负数，代码会保留该坐标。
- 模板匹配区域默认是 POS 窗口矩形，而不是整个桌面，也不是整块显示器。
- 坐标兜底基于 POS 窗口左上角加偏移，不基于主屏尺寸。
- POS 不应跨屏显示，否则窗口截图和坐标换算会不稳定。

## 模板的 DPI 自适应（换电脑 / 改 Windows 缩放）

背景：模板是固定像素比对的。实测伯俊 POS 界面按 **Windows 显示缩放（DPI）** 等比渲染，而不是随 POS 窗口大小缩放——把窗口从 1799×1172 拉到 2249×1465，同一模板不缩放匹配度仍有 0.92~0.97；缩短到 1439×938 时右侧控件只是被裁掉。跨电脑出问题主要是 DPI 不同（96/120/144/192…）。

```mermaid
flowchart LR
    A["模板截取保存"] --> B["metadata.json: filename → reference_dpi / window_width / window_height"]
    C["运行时 connect(): GetDpiForWindow(hwnd)"] --> D["scale = 当前 DPI / reference_dpi"]
    B --> D
    D --> E["_load_template_bgr_scaled: cv2.resize（缓存按 path+mtime+size+宽高）"]
    E --> F["matchTemplate → MatchResult 的宽高为缩放后像素尺寸"]
    G["旧模板无 metadata"] --> H["prepare_cashier 首次：对常见 DPI 档位逐个试探收银页必备模板，取最高分且过阈值 → legacy_reference_dpi 写回 metadata"]
    H --> D
```

实现要点：

- `config`: `template_scaling_enabled=True`、`template_reference_dpi=192.0`（仓库视频模板 2880×1800≈1440×900@200%）、`template_scale_min=0.35`、`template_scale_max=2.5`、`template_scale_discovery=True`；`TemplateConfig.reference_dpi` 可对单个模板覆盖。
- `window_layout.get_window_dpi(hwnd)`：优先 `GetDpiForWindow`，失败退回 `GetDpiForSystem`/屏幕 DC。没有窗口句柄时 `_window_dpi()` 返回 None → 不缩放（不影响测试）。
- `vision._load_template_bgr` 缓存改为带 `(mtime_ns, size)` 校验——「模板截取」覆盖同名 PNG 后立即生效；`_scaled_template_cache` 按 `(path,mtime,size,tw,th)` 缓存缩放结果。
- `find_template_in_image / find_template / find_template_with_static_fallback / wait_template` 都接受 `template_scale`；静态兜底（`date_label` 左侧 55% 文字）也按同比例缩放。
- `visual_driver._match_window_templates` / `_try_find_template` 为每个模板计算 `_template_scale_factor(name)` 并传入。
- `user_template_dir()`（`%USERPROFILE%\OrderEntryBot\templates`）与 `metadata.json` 同目录；两台电脑可各自校准，也可整目录拷贝。
- 旧模板：`_ensure_legacy_template_scaling()` 在 `prepare_cashier` 开头（每个驱动实例一次）用收银页必备节点做证人，扫 `COMMON_REFERENCE_DPIS=(96,120,144,168,192,216,240,288,336)` + `template_reference_dpi` + 当前 DPI；选匹配度最高且 ≥ 阈值的档位写入 `legacy_reference_dpi`，之后所有无自身记录的旧模板共用它。
- `template_capture._run_capture` 保存模板后调用 `record_template_capture(...)` 写采集 DPI 与窗口尺寸；模板列表状态会显示 `✓ 已截取（DPI 144）`。

限制：POS 窗口小于界面内容所需尺寸时右侧控件被裁掉，无法靠缩放补救；非 DPI 的应用内缩放可手动设置 `reference_dpi`；`date_label` 模板若包含日期数字，仍可用左侧静态文字兜底（缩放后同样适用）。

## 真实 POS 自动化策略

```mermaid
flowchart LR
    Step["需要操作 POS 控件"] --> TryVision["优先在 POS 窗口区域模板匹配"]
    TryVision --> Found{"找到控件?"}
    Found -->|是| ClickMatch["点击模板中心"]
    Found -->|否| Fallback["使用 POS 窗口内相对坐标"]
    Fallback --> Scaled["按当前 POS 窗口宽高缩放"]
    Scaled --> ClickPoint["点击全局坐标"]
    ClickMatch --> Log["记录日志"]
    ClickPoint --> Log
    Log --> Fail{"失败?"}
    Fail -->|是| Screenshot["截图并终止批次"]
    Fail -->|否| Next["继续下一步"]
```

## 打包

在 Windows PowerShell 中运行：

```powershell
.\scripts\build_windows.ps1
```

产物默认在：

```text
dist\OrderEntryBot\OrderEntryBot.exe
```
