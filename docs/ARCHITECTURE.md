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
    Driver --> POS["伯俊智能POS 客户端\n外接显示器全屏"]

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
| `order_entry_bot/ocr.py` | RapidOCR 日期文本识别、日期解析、下拉候选选择 |
| `order_entry_bot/config.py` | 自动化配置、模板、快捷键、POS 窗口内相对坐标 |
| `order_entry_bot/result_writer.py` | 输出 `outputs/result.xlsx` |
| `order_entry_bot/logger.py` | 输出 `logs/YYYY-MM-DD.txt` |
| `order_entry_bot/screenshots.py` | 失败时截取整屏 |
| `scripts/build_windows.ps1` | Windows 下安装依赖并打包 `.exe` |

## 多显示器自动化策略

实际使用中，本软件运行在笔记本主屏，`伯俊智能POS` 运行在外接显示器全屏。驱动需要避免把主屏坐标误用到 POS 上。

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
- 模板匹配区域默认是 POS 窗口矩形，而不是整个桌面。
- 坐标兜底基于 POS 窗口左上角加偏移，不基于主屏尺寸。
- POS 不应跨屏显示，否则窗口截图和坐标换算会不稳定。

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
