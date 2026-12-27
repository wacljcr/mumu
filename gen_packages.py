# regen-trigger: re-index voicesaver after debs stable
#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""扫描 debs/ 目录，生成 Packages / Packages.gz / Packages.bz2 / Release。

修复点（旧版只认 control.tar.gz，导致 xz 格式的 deb 解析出空 control，
Packages 缺 Package/Version 等字段，源在 Sileo/Zebra/Cydia 里显示空）：
  - 用通用 ar 解析读取 control.tar.{gz,xz,zst}，不再硬编码 .gz
  - 生成完索引后同步刷新 Release 的 MD5Sum/SHA1/SHA256 与 Date
  - Release 头固定为源名 我爱吃辣椒炒肉（不再沿用旧头，避免被覆盖回 yzdmm2024 / 架构警告）
"""
import os
import io
import re
import json
import gzip
import bz2
import time
import hashlib
import tarfile
import email.utils

HERE = os.path.dirname(os.path.abspath(__file__))
DEBS_DIR = os.path.join(HERE, 'debs')
PACKAGES_PATH = os.path.join(HERE, 'Packages')
RELEASE_PATH = os.path.join(HERE, 'Release')
ICON_BASE = 'https://wacljcr.github.io/mumu/icons'
DEPICTION_BASE = 'https://wacljcr.github.io/mumu/depictions'

FIELD_ORDER = [
    'Package', 'Name', 'Version', 'Architecture', 'Priority', 'Section',
    'Author', 'Maintainer', 'Depends', 'Pre-Depends', 'Conflicts', 'Firmware',
    'Replaces', 'Provides', 'Description', 'Tag', 'Icon',
    # 详情页：Sileo 优先用 SileoDepiction(原生 JSON)，Cydia/Zebra 用 Depiction(网页)
    # 不在这里登记就会被下面的白名单循环丢掉（Firmware 当年就是这么丢的）
    'Depiction', 'SileoDepiction',
]

# 越狱后必备：备份里的核心插件，统一归到一个分类下（Sileo 按 Section 分组）
SECTION_OVERRIDE = {
    'byg.iosios.net.appdata-rootless': '越狱后必备',
    'byg.iosios.net.settingsrevamp': '越狱后必备',
    'com.mrgcgamer.libgcuniversal': '越狱后必备',
    'com.opa334.altlist': '越狱后必备',
    'com.opa334.ccsupport': '越狱后必备',
    'com.opa334.libsandy': '越狱后必备',
    'com.roothide.patcher': '越狱后必备',
    'com.xybp888.callassist16.dopamine.roothide': '越狱后必备',
    'com.yzdmm.onyx': '越狱后必备',
    'ellekit': '越狱后必备',
    'file': '越狱后必备',
    'gawk': '越狱后必备',
    'libmagic1': '越狱后必备',
    'libmpfr6': '越狱后必备',
    'libxar1': '越狱后必备',
    'plutil': '越狱后必备',
    'preferenceloader': '越狱后必备',
    're.frida.server': '越狱后必备',
    'rootless-compat': '越狱后必备',
    'ws.hbang.alderis': '越狱后必备',
}

# 作者名统一：deb 里遗留下来的 yzdmm / yzdmm2024 一律在索引层改显示为 AUTHOR_NAME。
# 只改显示字段，不动 Package 包名 —— 包名一动，已装旧包的用户就收不到升级（同包名才认作同一插件）。
AUTHOR_NAME = 'wacljcr'
AUTHOR_ALIASES = ('yzdmm', 'yzdmm2024')

# Keep the public source description aligned with the current release. Historical
# binary control fields can contain feature and compatibility claims that no
# longer apply to the advertised package version.
DESCRIPTION_OVERRIDE = {
    'com.wacljcr.superscreenshot': (
        '超级截图支持局部与全屏截图、长截图、录屏、拼接、标注打码、图片文字识别、翻译、保存、复制和分享。'
        '8.0.74 支持分别选择 OCR 与翻译大模型，可配置兼容中转站的 API 地址、Key 和模型名，并提供视觉 OCR 与翻译一键测试。'
        '面向 Relaxin 越狱的 iOS 15.7.1 和 16.6.1，其他系统与越狱环境尚未验证。'
    ),
}


def normalize_author(info):
    for key in ('Author', 'Maintainer'):
        v = info.get(key)
        if v and v.strip().lower() in AUTHOR_ALIASES:
            info[key] = AUTHOR_NAME


def parse_ar(data):
    """极简 GNU ar 解析 -> {member_name: bytes}"""
    assert data[:8] == b'!<arch>\n', 'not an ar archive'
    members = {}
    off = 8
    while off + 60 <= len(data):
        header = data[off:off + 60]
        name = header[0:16].decode('utf-8', 'replace').rstrip()
        if name.endswith('/'):
            name = name[:-1].rstrip()
        size = int(header[48:58].decode().strip() or '0')
        off += 60
        body = data[off:off + size]
        off += size
        if size % 2 == 1:
            off += 1  # ar 2 字节对齐填充
        if name in ('', '/', '//'):
            continue
        members[name] = body
    return members


def extract_control(deb_path):
    """从 .deb 中提取 DEBIAN/control 内容（兼容 gz / xz / zst）"""
    with open(deb_path, 'rb') as f:
        data = f.read()
    members = parse_ar(data)
    ctrl_name = next((n for n in members if n.startswith('control.tar')), None)
    if not ctrl_name:
        return ''
    raw = members[ctrl_name]
    # 按实际魔数判定压缩格式，比后缀更稳（GNU ar 成员名可能带尾随空格）
    magic = raw[:6]
    if raw[:6] in (b'\xfd7zXZ\x00', b'\xfd7zXZ\x00\x00'):
        mode = 'r:xz'
    elif raw[:2] == b'\x1f\x8b':
        mode = 'r:gz'
    elif raw[:3] == b'BZh':
        mode = 'r:bz2'
    elif magic[:3] == b'\x28\xb5\x2f':  # zstd
        return ''
    else:
        mode = 'r:'
    try:
        with tarfile.open(fileobj=io.BytesIO(raw), mode=mode) as tar:
            for name in ('./control', 'control'):
                try:
                    f = tar.extractfile(name)
                except KeyError:
                    f = None
                if f:
                    return f.read().decode('utf-8', 'replace')
    except Exception as e:
        print(f'  ! 解压 {ctrl_name} 失败: {e}')
    return ''


def parse_control(text):
    d = {}
    last = None
    for line in text.splitlines():
        if line and not line[0].isspace() and ':' in line:
            key, val = line.split(':', 1)
            d[key.strip()] = val.strip()
            last = key.strip()
        elif line[:1] in (' ', '\t') and last:
            d[last] += '\n ' + line.strip()
    return d


def inject_icon(info):
    """icons/<Package>.png 存在 → Icon 强制指向本站 icons/（覆盖 control 里的旧字段）；
    control 里的 Icon 指向已失效的 yzdmm2024.github.io 且本地无图标 → 删除该字段，
    避免 Sileo/Cydia 请求死链导致图标不显示（2026-10-12 实机：旧域名整个站 404）。"""
    pkg = info.get('Package')
    if pkg:
        p = os.path.join(HERE, 'icons', pkg + '.png')
        if os.path.exists(p):
            info['Icon'] = ICON_BASE + '/' + pkg + '.png'
            return
    icon = info.get('Icon', '')
    if 'yzdmm2024.github.io' in icon:
        info.pop('Icon', None)


def inject_depiction(info):
    """depictions/<Package>.json|html 存在 → 把详情页地址写进索引。

    这是「更新记录跟着插件走」的关键：Sileo 里点开某个包，详情页会直接内嵌
    SileoDepiction 指向的 JSON，里面的「更新记录」tab 就是该插件专属的历史。
    没生成详情页的包不加字段，Sileo 就退回用 Description，不会变丑。
    """
    pkg = info.get('Package')
    if not pkg:
        return
    if os.path.exists(os.path.join(HERE, 'depictions', pkg + '.json')):
        info['SileoDepiction'] = DEPICTION_BASE + '/' + pkg + '.json'
    if os.path.exists(os.path.join(HERE, 'depictions', pkg + '.html')):
        info['Depiction'] = DEPICTION_BASE + '/' + pkg + '.html'


def ver_key(v):
    """版本号比较：2.3.9 < 2.3.50。把数字段抽成元组比（gen_depictions 也用这套）。"""
    v = (v or '').split('-')[0].split('+')[0]
    parts = [int(x) for x in re.findall(r'\d+', v)]
    return tuple(parts) if parts else (0,)


def load_release_urls():
    """读 release_urls.json（由 tools/publish_releases.py 生成）。

    默认返回 {}：Filename 一律指向 debs/（GitHub Pages 静态直链）。
    原因：国内直连 github.com 不稳定/超时，Sileo 从 Release 下载会失败；
    而 wacljcr.github.io（Pages）可达，所有 deb 都在 debs/ 里，能稳定下载。

    仅当环境变量 REPO_USE_RELEASE_URLS=1 时才读取 release_urls.json 指向
    GitHub Release 下载链接（用于需要 download_count 计数的场景，前提是
    网络能访问 github.com）。返回 {包名: 下载链接前缀}，没有则返回 {}。
    """
    if os.environ.get('REPO_USE_RELEASE_URLS', '0') != '1':
        return {}
    p = os.path.join(HERE, 'release_urls.json')
    if os.path.exists(p):
        try:
            with open(p, encoding='utf-8') as f:
                return json.load(f)
        except Exception as e:
            print(f'  ! release_urls.json 解析失败，Filename 退回 debs/: {e}')
    return {}


def latest_deb_files():
    """{包名: 该包最新版的 deb 文件名集合}。只有最新版才把 Filename 指向 Release，
    旧版本仍走 debs/（Sileo 默认只装最新版，旧版链接不影响计数）。"""
    best = {}
    for fn in os.listdir(DEBS_DIR):
        if not fn.endswith('.deb'):
            continue
        try:
            _d, info = get_deb_info(os.path.join(DEBS_DIR, fn))
        except Exception:
            continue
        pkg, ver = info.get('Package'), info.get('Version')
        if not pkg or not ver:
            continue
        if pkg not in best or ver_key(ver) > ver_key(best[pkg][0]):
            best[pkg] = (ver, {fn})
        elif ver == best[pkg][0]:
            best[pkg][1].add(fn)
    return {pkg: files for pkg, (_v, files) in best.items()}


def get_deb_info(deb_path):
    info = parse_control(extract_control(deb_path))
    filename = os.path.relpath(deb_path, HERE).replace('\\', '/')
    size = os.path.getsize(deb_path)
    with open(deb_path, 'rb') as f:
        data = f.read()
    info['Filename'] = filename
    info['Size'] = str(size)
    info['MD5sum'] = hashlib.md5(data).hexdigest()
    info['SHA1'] = hashlib.sha1(data).hexdigest()
    info['SHA256'] = hashlib.sha256(data).hexdigest()
    if info.get('Package') in SECTION_OVERRIDE:
        info['Section'] = SECTION_OVERRIDE[info['Package']]
    normalize_author(info)
    if info.get('Package') in DESCRIPTION_OVERRIDE:
        info['Description'] = DESCRIPTION_OVERRIDE[info['Package']]
    inject_icon(info)
    inject_depiction(info)
    return data, info


def format_entry(info):
    lines = []
    for k in FIELD_ORDER:
        if k in info:
            val = info[k]
            if '\n' in val:
                first, rest = val.split('\n', 1)
                lines.append(f'{k}: {first}')
                for r in rest.split('\n'):
                    lines.append(' ' + r.strip())
            else:
                lines.append(f'{k}: {val}')
    for k in ('Filename', 'Size', 'MD5sum', 'SHA1', 'SHA256'):
        lines.append(f'{k}: {info[k]}')
    return '\n'.join(lines) + '\n\n'


def build_release(content_str):
    # 固定源头：源名 我爱吃辣椒炒肉（gen.yml 推送时自动重生成 Release）
    header = (
        "Origin: 我爱吃辣椒炒肉\n"
        "Label: 我爱吃辣椒炒肉\n"
        "Suite: stable\n"
        "Codename: stable\n"
        "Version: 1.0\n"
        "Architectures: iphoneos-arm64 iphoneos-arm64e\n"
        "Components: main\n"
        "Description: 我爱吃辣椒炒肉（越狱插件）\n"
    )
    date = email.utils.formatdate(time.time(), usegmt=True)
    packages_bytes = content_str.encode('utf-8')
    files = {
        'Packages': packages_bytes,
        'Packages.gz': gzip.compress(packages_bytes, 9),
        'Packages.bz2': bz2.compress(packages_bytes, 9),
    }
    for fn, b in files.items():
        p = os.path.join(HERE, fn)
        with open(p, 'wb') as f:
            f.write(b)

    def block(algo):
        out = []
        for fn, b in files.items():
            if algo == 'MD5Sum':
                h = hashlib.md5(b).hexdigest()
            elif algo == 'SHA1':
                h = hashlib.sha1(b).hexdigest()
            elif algo == 'SHA256':
                h = hashlib.sha256(b).hexdigest()
            else:
                h = hashlib.new(algo.lower()).hexdigest(b)
            out.append(f' {h} {len(b)} {fn}')
        return f'{algo}:\n' + '\n'.join(out)

    release = header + f'Date: {date}\n\n'
    release += block('MD5Sum') + '\n'
    release += block('SHA1') + '\n'
    release += block('SHA256') + '\n'
    with open(RELEASE_PATH, 'w', encoding='utf-8') as f:
        f.write(release)
    return files


def main():
    entries = []
    count = 0
    # 有 release_urls.json（已发布 Release）时，把每个包最新版的 Filename
    # 指向 Release 下载链接 —— Sileo/Cydia 每次下载都会被 GitHub 自动计数。
    # 旧版本仍走 debs/（Sileo 默认只装最新版，旧版链接不影响计数）。
    rel_urls = load_release_urls()
    latest = latest_deb_files() if rel_urls else {}
    for fname in sorted(os.listdir(DEBS_DIR)):
        if not fname.endswith('.deb'):
            continue
        path = os.path.join(DEBS_DIR, fname)
        data, info = get_deb_info(path)
        if 'Package' not in info or 'Version' not in info:
            print(f'  ! 跳过（control 解析失败，缺 Package/Version）: {fname}')
            continue
        pkg = info.get('Package')
        if pkg in rel_urls and fname in latest.get(pkg, set()):
            info['Filename'] = f"{rel_urls[pkg]}/{fname}"
        entries.append(format_entry(info))
        count += 1
        print(f'  + {pkg} {info.get("Version")}  [{fname}]')

    content = ''.join(entries)
    # 二进制写入，避免 Windows 文本模式把 \n 转成 \r\n 导致与 Release 校验和不一致
    with open(PACKAGES_PATH, 'wb') as f:
        f.write(content.encode('utf-8'))

    files = build_release(content)

    print(f'\n  Packages: {len(content)} bytes, {count} 个包')
    print(f'  Packages.gz: {len(files["Packages.gz"])} bytes')
    print(f'  Packages.bz2: {len(files["Packages.bz2"])} bytes')
    print('  Release: 已同步校验和')
    print('  Done!')


if __name__ == '__main__':
    main()
# note: icons/ 目录变更也会触发重建（gen.yml paths: icons/**）
