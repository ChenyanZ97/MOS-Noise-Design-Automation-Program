"""Check the offline help, source quick start, and shipped example inputs."""
import configparser
from html import unescape
from html.parser import HTMLParser
import json
from pathlib import Path
import re
import struct
import unittest
from urllib.parse import unquote, urlsplit
import xml.etree.ElementTree as ET
import zlib

SOURCE = Path(__file__).resolve().parents[2]
DOCS = SOURCE / 'docs'
HELP_ASSETS = (
    'hearing-loop-verification.png', 'hearing-loop-weighted.png', 'ctia-weighted.png',
    'cmos18tt-parser.png', 'fitting-preview.png', 'cmos18tt-noise-fit.png',
)
GUIDES = ('fitting.md', 'example-ctia.md', 'example-hearing-loop.md')
GUIDE_IMAGES = {
    'fitting.md': (
        'cmos18tt-parser.png', 'cmos18tt-noise-fit.png',
        'quick-start/fitting-settings.png', 'quick-start/fitting-nch-tt.png',
        'quick-start/fitting-preview.png', 'quick-start/fitting-stored-results.png',
    ),
    'example-ctia.md': (
        'ctia-weighted.png', 'quick-start/ctia-loaded.png', 'quick-start/ctia-application.png',
        'quick-start/ctia-schematic-configuration.png', 'quick-start/ctia-process.png',
        'quick-start/ctia-fixed-length.png', 'quick-start/ctia-lowest-iap.png',
        'quick-start/ctia-lut-settings.png', 'quick-start/ctia-lut-map.png',
        'quick-start/ctia-verification.png',
    ),
    'example-hearing-loop.md': (
        'hearing-loop-weighted.png', 'quick-start/hearing-loop-run-summary.png',
        'quick-start/hearing-loop-design-results.png', 'quick-start/hearing-loop-verification.png',
    ),
}
RELEASE = 'https://github.com/ChenyanZ97/MOS-Noise-Design-Automation-Program/releases/download/v1.0.0'
README_REFERENCES = {
    'SLiCAP': 'https://github.com/SLiCAP/SLiCAP_python',
    'ngspice': 'https://ngspice.sourceforge.io/',
    'ngspice 45.2': 'https://ngspice.sourceforge.io/',
    'ZIP archive': f'{RELEASE}/MOS-NDAP-v1.0.0-windows-x64.zip',
    '`.tar.gz` archive': f'{RELEASE}/MOS-NDAP-v1.0.0-linux-x64.tar.gz',
}
DEFAULT_CORNER = 'If the library has no process-corner sections, MOS-NDAP lists its models under TT by default.'
CASES = (
    ('ctia', 'CTIA_CMOS18TT.ini', 'Trimp', 'I1', '447.214', '306.564', '1.000000000'),
    ('hearing-loop', 'hearing_loop_CMOS18TT.ini', 'HearingLoop', 'V1',
     '16.9604', '16.8580', '1.788854382'),
)


class Page(HTMLParser):
    def __init__(self, text):
        super().__init__()
        self.ids, self.references, self.images, self.scripts = [], [], [], []
        self.figure_images = []
        self.link = None
        self.in_figure = False
        self.feed(text)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if 'id' in attrs:
            self.ids.append(attrs['id'])
        for key in ('src', 'href'):
            if key in attrs:
                self.references.append((tag, key, attrs[key]))
        if tag == 'figure':
            self.in_figure = True
        if tag == 'a':
            self.link = attrs.get('href')
        if tag == 'img':
            self.images.append(attrs)
            if self.in_figure:
                self.figure_images.append((self.link, attrs))
        if tag == 'script':
            self.scripts.append(attrs)

    def handle_endtag(self, tag):
        if tag == 'a':
            self.link = None
        if tag == 'figure':
            self.in_figure = False


class OfflineHelpTests(unittest.TestCase):
    def setUp(self):
        self.html = DOCS / 'index.html'
        self.text = self.html.read_text(encoding='utf8')
        self.page = Page(self.text)

    def assert_local_link(self, origin, ref):
        url = urlsplit(ref)
        self.assertFalse(url.scheme or url.netloc, ref)
        target = (origin.parent / unquote(url.path)).resolve() if url.path else origin
        self.assertTrue(target.is_relative_to(SOURCE), ref)
        self.assertTrue(target.is_file(), ref)
        if url.fragment:
            text = target.read_text(encoding='utf8')
            if target.suffix == '.md':
                anchors = {
                    re.sub(r'[^\w -]', '', heading.lower()).replace(' ', '-')
                    for heading in re.findall(r'^#+ (.+)$', text, flags=re.MULTILINE)
                }
            else:
                anchors = Page(text).ids
            self.assertIn(unquote(url.fragment), anchors, ref)

    def test_html_assets_are_local_and_links_resolve(self):
        self.assertEqual(len(self.page.ids), len(set(self.page.ids)), 'duplicate anchors')
        for _, _, ref in self.page.references:
            with self.subTest(reference=ref):
                self.assert_local_link(self.html, ref)
        self.assertFalse(self.page.scripts)
        self.assertIn('<h1>MOS-NDAP</h1>', self.text)
        self.assertRegex(self.text, r'<meta name="viewport" content="width=device-width')
        css = (DOCS / 'assets/help.css').read_text(encoding='utf8')
        self.assertNotRegex(css, r'(?i)@import|https?://|url\(')

    def test_markdown_links_resolve_and_readme_distinguishes_source_and_release(self):
        readme = SOURCE / 'README.md'
        for path in (readme, *(DOCS / name for name in GUIDES)):
            text = path.read_text(encoding='utf8')
            if path == readme:
                for label, url in README_REFERENCES.items():
                    link = f'[{label}]({url})'
                    self.assertEqual(text.count(link), 1)
                    text = text.replace(link, '', 1)
            refs = re.findall(r'\]\(([^)]+)\)', text)
            refs += re.findall(r'(?:src|href)="([^"]+)"', text)
            for ref in refs:
                with self.subTest(path=path.name, reference=ref):
                    self.assert_local_link(path, ref)
        text = readme.read_text(encoding='utf8')
        self.assertIn("'<path to ngspice_con.exe>' -Run", text)
        self.assertIn("'<path to ngspice>' --run", text)
        self.assertIn('git pull --ff-only', text)
        _, start = text.split('## Quick start\n', 1)
        self.assertIn('Released archives contain the examples shipped with that release.', start)
        self.assertIn('**Open HTML help**', start)
        self.assertIn('**Load input data**', start)
        action = 'start MOS-NDAP with MOSNDAP_WORKSPACE set to the absolute path of a new, empty folder'
        for guide in (start.replace('`', ''), re.sub(r'</?code>', '', self.text)):
            self.assertIn(action, guide)
        self.assertCountEqual(re.findall(r'\]\(docs/([^/)]+)\)', start), (*GUIDES, 'THIRD_PARTY_NOTICES.md'))
        self.assertCountEqual(re.findall(r'\]\(Input_Data/ini/([^/)]+)\)', start), [case[1] for case in CASES])

    def test_guide_tables_center_header_and_body(self):
        for guide in GUIDES:
            with self.subTest(guide=guide):
                text = (DOCS / guide).read_text(encoding='utf8')
                tables = re.findall(r'<table align="center">(.*?)</table>', text, re.DOTALL)
                self.assertEqual(len(tables), 1)
                self.assertEqual(len(re.findall(r'<table\b', text)), len(tables))
                for tag in ('th', 'td'):
                    cells = re.findall(rf'<{tag}\b[^>]*>', tables[0])
                    self.assertTrue(cells, tag)
                    self.assertTrue(all('align="center"' in cell for cell in cells), cells)

    def test_html_and_markdown_use_same_cases_and_results(self):
        self.assertCountEqual(
            {ref.split('/')[-1] for _, _, ref in self.page.references if '/ini/' in ref},
            [case[1] for case in CASES],
        )
        for slug, filename, _, _, ekv, bsim, length in CASES:
            with self.subTest(case=slug):
                md = (DOCS / f'example-{slug}.md').read_text(encoding='utf8')
                for text in (self.text, md):
                    for value in (filename, 'Lowest IAP', ekv, bsim, length):
                        self.assertIn(value, text)
                    self.assertIn('ngspice / BSIM3 weighted RMS', text)

    def test_workflow_stages_and_checkpoints(self):
        workflows = (
            ('ctia', 'example-ctia.md',
             ('ctia-load', 'ctia-application', 'ctia-process', 'ctia-algorithmic', 'ctia-lut', 'verify'),
             ('Schematic configurations', 'Save and check', 'Algorithmic automation set-up',
              'Run summary', 'Use L range from algorithmic automation', 'LUT design space',
              'Select and verify this data point')),
            ('hearing-loop', 'example-hearing-loop.md',
             ('hearing-loop-load', 'hearing-loop-run', 'hearing-loop-verify'),
             ('Execute design', 'Run summary', 'five-point logarithmic scan', '0.8 to 4 µm')),
            ('fitting', 'fitting.md',
             ('fitting-parse', 'fitting-settings', 'fitting-confirm', 'fitting-results'),
             ('Add / Edit model library data', 'Read BSIM lib', 'Parse BSIM lib', 'Grid number',
              'Transistors for fitting',
              'Start fitting', 'Fitting Preview', 'Confirm fitting', 'View fitting data',
              'View output lib', 'View fitting graph', 'lib/BSIM/CMOS18TT.lib', DEFAULT_CORNER)),
        )
        for slug, filename, stages, checkpoints in workflows:
            with self.subTest(workflow=slug):
                section = self.text.split(f'<section id="{slug}">', 1)[1].split('</section>', 1)[0]
                self.assertEqual(tuple(re.findall(r'<li id="([^"]+)">', section)), stages)
                md = (DOCS / filename).read_text(encoding='utf8')
                self.assertEqual(re.findall(r'^## (\d+)\. ', md, re.MULTILINE),
                                 [str(n) for n in range(1, len(stages) + 1)])
                if slug != 'fitting':
                    checkpoints += ('Load input data', 'Lowest IAP [Algorithmic]', 'Verified data',
                                    'SLiCAP weighted spectrum', 'NGspice weighted spectrum',
                                    'Reference run: Lowest IAP')
                    self.assertIn('href="#fitting">fitting</a>', section)
                    self.assertIn('[fitting](fitting.md)', md)
                plain_section = unescape(re.sub(r'<[^>]+>', '', section))
                for checkpoint in checkpoints:
                    self.assertIn(checkpoint, plain_section)
                    self.assertIn(checkpoint, md)
                if slug == 'ctia':
                    html_lut = section.split('<li id="ctia-lut">', 1)[1].split('</li>', 1)[0]
                    md_lut = md.split('## 5. Explore the LUT design space', 1)[1].split('## 6.', 1)[0]
                    for lut in (html_lut, md_lut):
                        for checkpoint in ('657,152', '0.2–0.6 V', '9 of 11'):
                            self.assertIn(checkpoint, lut)
                    self.assertIn('360–390 µV', html_lut)
                    for checkpoint in ('L = `1e-6` to `4e-6` m', '50 points/decade', '103,628',
                                       '13,902', '2,207', '3.60e-4 to 3.90e-4 V'):
                        self.assertIn(checkpoint, md_lut)
                if slug == 'fitting':
                    for guide in (plain_section, md.replace('`', '')):
                        for checkpoint in ('Wmin = 2.2e-7', 'Wmax = 1.01e-4',
                                           'Lmin = 1.8e-7', 'Lmax = 4e-6'):
                            self.assertIn(checkpoint, guide.replace('**', ''))
        self.assertIn(('a', 'href', '#verify'), self.page.references)
        self.assertIn('<dt>Example process</dt>', self.text)
        self.assertLess(self.text.index('<section id="hearing-loop">'), self.text.index('<section id="ctia">'))

    def test_figures_link_to_full_size_and_markdown_caps_width(self):
        self.assertCountEqual(
            [attrs['src'] for _, attrs in self.page.figure_images],
            [f'assets/{folder}{name}' for folder, name in (
                ('quick-start/', name) if name in ('hearing-loop-verification.png', 'fitting-preview.png')
                else ('', name) for name in HELP_ASSETS)],
        )
        for link, attrs in self.page.figure_images:
            self.assertEqual(link, attrs['src'])
            self.assertTrue(attrs['alt'].strip())
        for page in GUIDES:
            text = (DOCS / page).read_text(encoding='utf8')
            matches = re.findall(
                r'<p align="center">\s*<a href="([^"]+)"><img src="([^"]+)"'
                r' width="(\d+)" alt="([^"]+)"></a>\s*</p>', text)
            expected = [f'assets/{name}' for name in GUIDE_IMAGES[page]]
            self.assertCountEqual([src for _, src, _, _ in matches], expected, page)
            self.assertEqual(len(Page(text).images), len(matches), page)
            for link, src, width, alt in matches:
                with self.subTest(page=page, image=src):
                    self.assertEqual(link, src)
                    self.assertTrue(alt.strip())
                    self.assertIn(int(width), range(1, 901))

    def test_png_figures_are_complete(self):
        markdown_screenshots = [
            attrs for name in GUIDES
            for attrs in Page((DOCS / name).read_text(encoding='utf8')).images
        ]
        for attrs in self.page.images + markdown_screenshots:
            self.assertTrue(attrs.get('alt', '').strip())
            path = DOCS / attrs['src']
            if path.suffix != '.png':
                ET.parse(path)
                continue
            data = path.read_bytes()
            self.assertEqual(data[:8], b'\x89PNG\r\n\x1a\n')
            image_size = struct.unpack_from('>2I', data, 16)
            if 'height' in attrs:
                self.assertEqual(image_size, (int(attrs['width']), int(attrs['height'])))
            else:
                self.assertGreaterEqual(image_size[0], int(attrs['width']))
                self.assertGreater(image_size[1], 0)
            position, seen_end = 8, False
            while position < len(data):
                size, = struct.unpack_from('>I', data, position)
                chunk = data[position+4:position+8+size]
                checksum, = struct.unpack_from('>I', data, position+8+size)
                self.assertEqual(zlib.crc32(chunk), checksum, path.name)
                position += size + 12
                if chunk[:4] == b'IEND':
                    seen_end = True
                    break
            self.assertTrue(seen_end)
            self.assertEqual(position, len(data))

    def test_examples_have_self_contained_native_schematics(self):
        for _, _, schematic, source, *_ in CASES:
            with self.subTest(schematic=schematic):
                path = SOURCE / f'Input_Data/sch/{schematic}.slicap_sch'
                data = json.loads(path.read_text(encoding='utf8'))
                symbols = ET.parse(str(path) + '.symbols')
                available = {node.get('id') for node in symbols.iter() if node.get('id')}
                self.assertLessEqual({item['symbol_name'] for item in data['components']}, available)
                style = configparser.ConfigParser()
                style.read(str(path) + '.ini')
                self.assertIn('wire', style)
                self.assertIn('N1', {item['instance_id'] for item in data['components']})
                self.assertFalse(data['libs'], 'example references an additional process library')
                self.assertEqual(data['analysis_items'][0]['source'], [source])
                self.assertEqual(data['analysis_items'][0]['detector'], [['V', 'out']])

    def test_case_inputs_match_documented_settings(self):
        for i, (_, filename, schematic, *_) in enumerate(CASES):
            with self.subTest(case=filename):
                config = configparser.ConfigParser()
                config.read_string((SOURCE / 'Input_Data/ini' / filename).read_text(encoding='utf8'))
                self.assertEqual(config['process']['bsim_lib'], 'lib/BSIM/CMOS18TT.lib')
                self.assertEqual(config['process']['lib_type'], 'lib')
                self.assertEqual(config['process'].getfloat('l_min'), 1.8e-7)
                self.assertEqual(config['process'].getfloat('l_max'), 4e-6)
                self.assertEqual(config['process']['mos_model'], 'nch')
                self.assertEqual(config['process']['corner'], 'TT')
                app = config['application']
                self.assertEqual(app['slicap_sch'], f'Input_Data/sch/{schematic}.slicap_sch')
                self.assertEqual(app['nullor'], 'N1')
                self.assertEqual(app.getint('n_in'), i + 1)
                self.assertEqual(app.getint('points'), 50)
                self.assertEqual(app.getfloat('f_min'), (100e3, 20)[i])
                self.assertEqual(app.getfloat('f_max'), (100e6, 20e3)[i])
                self.assertNotIn('a_max', app)
                self.assertEqual(app.getfloat('rms_noise'), (5e-4, 2e-5)[i])
                self.assertEqual(app.getfloat('i_max'), (1e-3, 3e-6)[i])
                self.assertEqual(app.getfloat('r'), (0.8, 0.7)[i])
                self.assertEqual(config['verify'].getfloat('vds'), 0.9)
                self.assertEqual(config['verify'].getfloat('vsb'), 0)
                design = config['design']
                if i == 0:
                    self.assertEqual(set(config['filters']), {'cds', 'lp'})
                    self.assertEqual(json.loads(config['filters']['cds']), {'tau': 100e-9})
                    self.assertEqual(json.loads(config['filters']['lp']),
                                     {'char': 'Butterworth', 'f_c': 10e6, 'order': 2})
                    self.assertFalse(design.getboolean('scan_enabled'))
                    self.assertEqual(design.getfloat('l_spec'), 1e-6)
                    lut = config['lut']
                    for axis, bounds in (('w', (2e-6, 1e-3)), ('l', (1e-6, 4e-6)),
                                         ('i', (1e-6, 1e-3)), ('vgs', (0.2, 0.6))):
                        self.assertEqual(tuple(lut.getfloat(f'{axis}_{end}') for end in ('min', 'max')),
                                         bounds)
                    for axis in ('w', 'l', 'i'):
                        self.assertEqual(lut.getfloat(f'points_{axis}'), 50)
                    self.assertTrue(lut.getboolean('use_current_budget'))
                    self.assertTrue(lut.getboolean('use_voltage_bounds'))
                    self.assertFalse(lut.getboolean('use_area_budget'))
                    self.assertFalse(config['gui'].getboolean('lut_use_algorithmic_length'))
                else:
                    self.assertEqual(set(config['filters']), {'din_a'})
                    self.assertTrue(design.getboolean('scan_enabled'))
                    self.assertEqual(design['scan_spacing'], 'log')
                    self.assertEqual(design.getint('scan_points'), 5)
                    self.assertEqual(design.getfloat('scan_start'), 0.8e-6)
                    self.assertEqual(design.getfloat('scan_stop'), 4e-6)


if __name__ == '__main__':
    unittest.main()
