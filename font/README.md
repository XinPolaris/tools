# 字体裁剪与补字

本工具为油烟机项目生成常规、加粗两份裁剪字体。后续遇到不支持的文字，日常流程为：**追加 `extra_chars.txt` → 重新裁剪 → 校验 → 替换项目资源**。

继续保留现有裁剪方式，控制 Flash 占用。补充少量字符时，只需更新补充字符集。

## 1. 追加需要支持的字符

编辑 [input/chars/extra_chars.txt](input/chars/extra_chars.txt)，使用 **UTF-8 无 BOM** 保存，保留已有内容，在末尾追加需要支持的文字或符号。例如当前内容：

```text
內咾焗換決
嚱巉豗砯·
```

- 可以追加单个字符，也可以直接粘贴完整文案；生成脚本会合并、去重。
- 换行只用于整理，生成时会移除。文件中只放需要保留的字符，不写说明或注释，不用制表符缩进。
- 空格和标点也属于字符，缺少时同样需要补充。
- `·`（U+00B7）和 `・`（U+30FB）是不同字符。本次译名间隔点补充的是 **`·`（U+00B7）**。
- 不直接编辑 `subset_chars.txt`，它会在每次生成时自动覆盖。

## 2. 重新生成字体

环境需要 Python 3、`fonttools`，并且命令行能找到 `pyftsubset`。缺少依赖时，可在所用 Python 环境中执行 `python -m pip install fonttools`；用 `Get-Command pyftsubset` 确认命令可用。

在 PowerShell 执行：

```powershell
Set-Location -LiteralPath 'D:\tools\font'
python .\font_subset_batch.py
```

脚本会自动合并以下三个文件：

| 文件 | 用途 |
| --- | --- |
| `input/chars/chars.txt` | 基础字符集 |
| `input/chars/recipe_chars.txt` | 菜谱补充字符集 |
| `input/chars/extra_chars.txt` | 后续人工补充的字符 |

合并结果写入 `input/chars/subset_chars.txt`，然后使用以下原始字体生成输出：

| 原始字体 | 生成文件 |
| --- | --- |
| `input/SourceHanSansSC-Regular.otf` | `output/SourceHanSansSC-Regular.ttf` |
| `input/SourceHanSansSC-Bold.otf` | `output/SourceHanSansSC-Bold.ttf` |

确认日志中两份字体都出现“输出完成”。现有脚本遇到原始字体不存在时会提示“跳过”，因此不能只根据进程退出成功判断两份字体都已更新。

## 3. 校验字符覆盖

生成成功仍需检查实际字符覆盖。`pyftsubset` 默认会忽略原始字体中不存在的 Unicode 字符；仅把字符写入文本文件，并不能保证输出一定支持它。

下面的 PowerShell 命令会检查**两份输出是否覆盖合并字符集的全部字符**。它只读取文件，缺字时列出 Unicode 编码并返回非零退出码：

```powershell
@'
from pathlib import Path
from fontTools.ttLib import TTFont

root = Path(r"D:\tools\font")
required = set((root / "input/chars/subset_chars.txt").read_text(encoding="utf-8")) - {"\r", "\n"}
failed = False
for name in ("SourceHanSansSC-Regular.ttf", "SourceHanSansSC-Bold.ttf"):
    with TTFont(root / "output" / name) as font:
        supported = set(font.getBestCmap())
    missing = sorted(ord(char) for char in required if ord(char) not in supported)
    print(name, "missing:", " ".join(f"U+{code:04X}" for code in missing) or "none")
    failed = failed or bool(missing)
raise SystemExit(1 if failed else 0)
'@ | python -
```

两份都显示 `missing: none` 才表示合并字符集覆盖检查通过。上面的 Python 管道代码只使用 ASCII，待检查的中文直接从 UTF-8 文件读取。

也可以在 [check_font.py](check_font.py) 的现有 `check_chars` 列表末尾追加重点回归字符，再运行：

```powershell
python .\check_font.py
```

`check_font.py` 目前只打印结果，即使存在“不支持”也不会返回失败退出码，需要查看输出。

如果仍然缺字，依次检查：

1. 实际文案的 Unicode 编码是否与补充字符一致，尤其是外观接近的标点。
2. 字符是否已经进入 `extra_chars.txt` 和重新生成的 `subset_chars.txt`。
3. 两份原始字体是否包含该字符；原始字体也不支持时，需要另行处理字形来源。
4. 是否重新生成了两份输出，以及项目、设备是否已经使用最新文件。

## 4. 替换当前油烟机项目资源

当前工程实际使用的是裁剪后的**思源黑体**，项目资源沿用 `OPPOSanS*.ttf` 文件名。对应关系如下：

| 工具输出 | 项目目标文件 |
| --- | --- |
| `output/SourceHanSansSC-Regular.ttf` | `project_app/linux_app_fotile/project/04_hood/res/font/OPPOSanSR.ttf` |
| `output/SourceHanSansSC-Bold.ttf` | `project_app/linux_app_fotile/project/04_hood/res/font/OPPOSanSB.ttf` |

校验通过后，先保留项目旧字体备份，再覆盖对应文件。以下命令针对当前已核对的工作区 `D:\project_linux\04-ranghood`；切换工作区时先调整目标路径。备份放在项目会话目录等资源目录之外。

```powershell
Copy-Item -LiteralPath 'D:\tools\font\output\SourceHanSansSC-Regular.ttf' -Destination 'D:\project_linux\04-ranghood\project_app\linux_app_fotile\project\04_hood\res\font\OPPOSanSR.ttf' -Force
Copy-Item -LiteralPath 'D:\tools\font\output\SourceHanSansSC-Bold.ttf' -Destination 'D:\project_linux\04-ranghood\project_app\linux_app_fotile\project\04_hood\res\font\OPPOSanSB.ttf' -Force
```

替换后核对两份文件与输出一致，查看文件体积和 Git 差异，确认变更范围符合预期。保留项目文件名即可继续沿用已有加载路径，无需修改页面代码。

固件按项目约定在服务器编译，更新设备后验证实际回显、字号和布局。本工具本地生成的是字体资源。

## 其他脚本的用途

日常补字直接执行上述流程。以下脚本用于重新组织基础或菜谱字符集，按需要单独使用：

| 脚本 | 用途与注意事项 |
| --- | --- |
| `extract_recipe_chars.py` | 从 `assest` 中的菜谱 Excel 提取汉字，更新 `recipe_chars.txt`；默认路径见脚本。 |
| `generate_chars_from_gb2312.py` | 按本地 `mappings/GB2312.TXT` 重建 `chars.txt`。旧表的点包含 U+30FB，所需 U+00B7 继续由补充字符集保留。 |
| `generate_chars_from_gbk.py` | 按 GBK 重建 `chars.txt`，字符范围和输出体积会扩大；使用前评估 Flash 余量。 |
| `generate_chars_from_common_8105.py` | 重建 `chars.txt`，依赖 `input/chars/common_8105.txt`。 |
| `generate_chars_from_recipe_names.py` | 根据菜谱字符和基础标点重建 `chars.txt`。 |

以上 `generate_chars_from_*.py` 都会覆盖同一个 `chars.txt`，不要为日常补字依次运行它们。`input` 下其他 OPPO 字体不是当前批处理脚本使用的原始字体。

参考：[fontTools 裁剪工具说明](https://fonttools.readthedocs.io/en/latest/subset/index.html)。
