"""检查工程内文档链接与标题锚点，不访问网络或导入产品模块。

支持行内 Markdown 链接/图片、HTML a/img 的 href/src，以及 ATX/Setext 标题；
忽略围栏代码、行内代码和 HTML 注释。不是完整 Markdown 解析器：引用式链接、
缩进代码块和扩展语法不在检查范围内，不能据此声称任意 Markdown 均已验证。
"""
from pathlib import Path
from html import unescape
import json
import re
import subprocess
import unicodedata
from urllib.parse import unquote, urlsplit

ROOT = next(p for p in Path(__file__).resolve().parents if (p / 'pyproject.toml').is_file())


def without_code(text, *, inline=True):
    def blank(value):
        return ''.join('\n' if char == '\n' else ' ' for char in value)

    result = []
    fence = None
    for line in text.splitlines(keepends=True):
        match = re.match(r'^ {0,3}(`{3,}|~{3,})(.*)$', line.rstrip('\r\n'))
        if fence:
            result.append(blank(line))
            if match and match[1][0] == fence[0] and len(match[1]) >= fence[1] and not match[2].strip():
                fence = None
        elif match:
            fence = (match[1][0], len(match[1]))
            result.append(blank(line))
        else:
            result.append(line)
    text = re.sub(r'<!--.*?-->', lambda match: blank(match[0]), ''.join(result), flags=re.S)
    if inline:
        text = re.sub(r'(?<!`)(`+)(?!`)([\s\S]*?)(?<!`)\1(?!`)', lambda match: blank(match[0]), text)
    return text


def anchors(path):
    result = set()
    duplicates = {}
    text = without_code(path.read_text(encoding='utf-8-sig'), inline=False)
    headings = list(re.finditer(r'^ {0,3}#{1,6}\s+(.+?)(?:\s+#+)?\s*$', text, re.M))
    headings += list(re.finditer(r'^([^\n]+)\n {0,3}(?:=+|-+)\s*$', text, re.M))
    result.update(re.findall(r'<(?:a|h[1-6])\b[^>]*(?:id|name)=[\"\']([^\"\']+)', text, re.I))
    for heading in sorted(headings, key=lambda match: match.start()):
        value = heading[1]
        value = re.sub(r'\[([^]]+)\]\([^)]*\)', r'\1', value)
        value = unescape(re.sub(r'<[^>]*>', '', value)).lower().replace('`', '')
        slug = ''.join(c for c in value if c in '-_ ' or unicodedata.category(c)[0] in 'LN').replace(' ', '-')
        number = duplicates.get(slug, 0)
        candidate = slug + (f'-{number}' if number else '')
        while candidate in result:
            number += 1
            candidate = f'{slug}-{number}'
        result.add(candidate)
        duplicates[slug] = number + 1
    return result


def documentation_files(root):
    # NUL 分隔保留中文、空格和换行文件名，不受 core.quotePath 设置影响。
    tracked = subprocess.check_output(['git', '-C', str(root), 'ls-files', '-z'])
    new_docs = subprocess.check_output(['git', '-C', str(root), 'ls-files', '-z', '--others', '--exclude-standard', '--', 'docs/'])
    names = (tracked + new_docs).decode('utf-8').split('\0')
    return {root / name for name in names if name.lower().endswith(('.md', '.mdx')) and (root / name).is_file()}


def links(text):
    text = without_code(text)
    pattern = r'!?\[[^\]\n]*\]\(\s*(<[^>\n]+>|(?:[^\s()\\]|\\.|\([^()]*\))+)(?:\s+[\"\'][^\n]*?[\"\'])?\s*\)'
    for match in re.finditer(pattern, text):
        yield match[1].strip('<>')
    for match in re.finditer(r'<(?:a|img)\b[^>]*?\b(?:href|src)=[\"\']([^\"\']+)[\"\'][^>]*>', text, re.I):
        yield unescape(match[1])


def check_links(root):
    files = documentation_files(root)
    failures = []
    checked = 0
    anchor_cache = {}
    for path in sorted(files):
        for value in links(path.read_text(encoding='utf-8-sig')):
            address = urlsplit(value)
            if re.match(r'^[A-Za-z]:[\\/]', value):
                checked += 1
                failures.append({'source': path.relative_to(root).as_posix(), 'target': value})
                continue
            if address.scheme or value.startswith('//') or '<' in value or '$' in value:
                continue
            if value.startswith('/'):
                target = (root / unquote(address.path).lstrip('/')).resolve()
            else:
                target = (path.parent / unquote(address.path)).resolve() if address.path else path
            checked += 1
            invalid = not target.is_relative_to(root) or not target.exists()
            if not invalid and address.fragment and target.is_file() and target.suffix.lower() in ('.md', '.mdx'):
                if target not in anchor_cache:
                    anchor_cache[target] = anchors(target)
                invalid = unquote(address.fragment) not in anchor_cache[target]
            if invalid:
                failures.append({'source': path.relative_to(root).as_posix(), 'target': value})
    return {'files': len(files), 'checked': checked, 'failures': failures, 'fields': {'files': '检查文档数量', 'checked': '工程内链接检查数量', 'failures': '失效目标或锚点', 'source': '来源文档', 'target': '链接目标'}}


def main():
    report = check_links(ROOT)
    destination = ROOT / '.local/cache/acceptance/doc-links.json'
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps(report, ensure_ascii=False))
    raise SystemExit(bool(report['failures']))


if __name__ == '__main__':
    main()
