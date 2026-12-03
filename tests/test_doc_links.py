"""文档链接检查：真实 Git 文件枚举与容易误报、漏检的文档示例。"""
from pathlib import Path
import importlib.util
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('doc_links', ROOT / 'scripts/check-doc-links.py')
doc_links = importlib.util.module_from_spec(spec)
spec.loader.exec_module(doc_links)


@pytest.fixture
def repository(tmp_path):
    subprocess.run(['git', 'init', '--quiet', str(tmp_path)], check=True)
    return tmp_path


def write(root, name, text):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding='utf-8')
    return path


def track(root, *names):
    subprocess.run(['git', '-C', str(root), 'add', '--', *names], check=True)


def test_chinese_tracked_names_outside_docs_are_checked(repository):
    write(repository, '模块/说明.MD', '[坏链接](不存在.md)\n')
    track(repository, '模块/说明.MD')
    report = doc_links.check_links(repository)
    assert report['files'] == 1
    assert report['failures'] == [{'source': '模块/说明.MD', 'target': '不存在.md'}]


def test_untracked_module_docs_join_tracked_files_without_scanning_ignored_artifacts(repository):
    write(repository, 'README.md', '# 项目\n')
    track(repository, 'README.md')
    write(repository, 'docs/new.md', '[坏链接](missing.md)\n')
    write(repository, '.local/large-tree/report.md', '[示例](missing-local.md)\n')
    write(repository, 'modules/example/README.md', '[模块资料](missing-module.md)\n')
    write(repository, '.gitignore', '/.local/\ndocs/ignored/\n')
    write(repository, 'docs/ignored/report.md', '[被忽略](missing-ignored.md)\n')
    report = doc_links.check_links(repository)
    assert report['files'] == 3
    assert report['failures'] == [{'source': 'docs/new.md', 'target': 'missing.md'},
                                  {'source': 'modules/example/README.md', 'target': 'missing-module.md'}]


def test_code_examples_and_comments_are_not_links(repository):
    write(repository, 'README.md', '''# 示例
图片语法 `![图注](图片直链)`，以及 ``[嵌入`字符](unused.md)``。
````markdown
```python
[代码](missing-one.md)
```
[仍在代码里](missing-two.md)
````
~~~text
[代码](missing-three.md)
~~~
<!-- [注释](missing-four.md) -->
[真正的链接](missing-real.md)
''')
    track(repository, 'README.md')
    report = doc_links.check_links(repository)
    assert report['checked'] == 1
    assert report['failures'] == [{'source': 'README.md', 'target': 'missing-real.md'}]


def test_spaces_encoded_chinese_paths_titles_and_parentheses(repository):
    write(repository, 'docs/中文 空格 (版本).md', '# 配置与 `状态`\n')
    write(repository, 'README.md', '''[带空格](<docs/中文 空格 (版本).md#配置与-状态> "说明")
[编码](docs/%E4%B8%AD%E6%96%87%20%E7%A9%BA%E6%A0%BC%20%28%E7%89%88%E6%9C%AC%29.md#配置与-状态)
[括号](docs/choice(v2).md)
''')
    write(repository, 'docs/choice(v2).md', '# 另一个\n')
    track(repository, 'README.md', 'docs')
    report = doc_links.check_links(repository)
    assert report['checked'] == 3
    assert report['failures'] == []


def test_duplicate_and_formatted_heading_anchors_and_missing_anchor(repository):
    write(repository, 'docs/target.md', '''# 中文与 `API`
## 重复
## 重复
## 重复
## **加粗**与[链接](target.md) ###
```
## 代码标题
```
''')
    write(repository, 'README.md', '''[标题](docs/target.md#中文与-api)
[第一次](docs/target.md#重复)
[第二次](docs/target.md#重复-1)
[第三次](docs/target.md#重复-2)
[格式](docs/target.md#加粗与链接)
[代码标题不是锚点](docs/target.md#代码标题)
''')
    track(repository, 'README.md', 'docs')
    report = doc_links.check_links(repository)
    assert report['failures'] == [{'source': 'README.md', 'target': 'docs/target.md#代码标题'}]


def test_html_navigation_and_images_are_checked(repository):
    write(repository, 'README.md', '''<a href="docs/target.md#manual">入口</a>
<img src="missing.png" alt="缺失图片">
<a href="https://example.invalid/not-contacted">外部链接</a>
''')
    write(repository, 'docs/target.md', '<a id="manual"></a>\n# 标题\n')
    track(repository, 'README.md', 'docs')
    report = doc_links.check_links(repository)
    assert report['checked'] == 2
    assert report['failures'] == [{'source': 'README.md', 'target': 'missing.png'}]


def test_mixed_setext_and_atx_headings_number_collisions_in_document_order(repository):
    write(repository, 'docs/target.md', '''混排
====
## 混排
## 混排-1
''')
    write(repository, 'README.md', '''[原始标题](docs/target.md#混排)
[自动编号](docs/target.md#混排-1)
[带编号的标题再次碰撞](docs/target.md#混排-1-1)
[不是文档顺序产生的锚点](docs/target.md#混排-2)
''')
    track(repository, 'README.md', 'docs')
    report = doc_links.check_links(repository)
    assert report['failures'] == [{'source': 'README.md', 'target': 'docs/target.md#混排-2'}]


def test_outside_and_machine_specific_paths_are_rejected(repository):
    write(repository, 'README.md', '[机器路径](D:/users/private.md)\n[目录外](../outside.md)\n')
    (repository.parent / 'outside.md').write_text('# 外部存在也不能依赖\n', encoding='utf-8')
    track(repository, 'README.md')
    report = doc_links.check_links(repository)
    assert report['failures'] == [
        {'source': 'README.md', 'target': 'D:/users/private.md'},
        {'source': 'README.md', 'target': '../outside.md'},
    ]


def test_non_markdown_asset_fragments_are_not_parsed_as_headings(repository):
    write(repository, 'README.md', '[图片区域](asset.svg#symbol)\n')
    write(repository, 'asset.svg', '<svg><symbol id="symbol"/></svg>')
    track(repository, 'README.md', 'asset.svg')
    report = doc_links.check_links(repository)
    assert report['checked'] == 1
    assert report['failures'] == []
