"""Check the offline guide, GitHub pages, and the two public cases."""
import configparser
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
HELP_ASSETS = ('ctia-weighted.png', 'hearing-loop-weighted.png', 'log018-parser.png')
GUIDES = ('fitting.md', 'example-ctia.md', 'example-hearing-loop.md')
QUICK_START_PNGS = {
    'fitting.md': ('fitting-settings', 'fitting-nch-tt', 'fitting-stored-results'),
    'example-ctia.md': ('ctia-loaded', 'ctia-application', 'ctia-schematic-configuration',
                        'ctia-process', 'ctia-fixed-length', 'ctia-lowest-iap', 'ctia-lut-settings',
                        'ctia-lut-map', 'ctia-verification'),
    'example-hearing-loop.md': ('hearing-loop-run-summary', 'hearing-loop-design-results'),
}
README_REFERENCES = {
    'SLiCAP': 'https://github.com/SLiCAP/SLiCAP_python',
    'ngspice': 'https://ngspice.sourceforge.io/',
    'ngspice 45.2': 'https://ngspice.sourceforge.io/',
}
MODEL_REFERENCE = 'https://groups.csail.mit.edu/cag/cagvlsi/toolflow.html'
MODEL_REFERENCE_LABEL = 'MIT CSAIL testchip tool-flow tutorial (optional external reference)'
CASES = (
    ('ctia', 'CTIA_log018.ini', 'Trimp', 'I1', '447.214', '342.500', '1.000000000'),
    ('hearing-loop', 'hearing_loop_log018.ini', 'HearingLoop', 'V1',
     '16.9604', '16.6996', '4.098780306'),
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
        citation = ('a', 'href', MODEL_REFERENCE)
        self.assertEqual(self.page.references.count(citation), 1)
        self.assertIn(f'<a href="{MODEL_REFERENCE}">{MODEL_REFERENCE_LABEL}</a>', self.text)
        for tag, attr, ref in self.page.references:
            with self.subTest(reference=ref):
                if (tag, attr, ref) != citation:
                    self.assert_local_link(self.html, ref)
        self.assertFalse(self.page.scripts)
        self.assertIn('<h1>MOS-NDAP</h1>', self.text)
        self.assertRegex(self.text, r'<meta name="viewport" content="width=device-width')
        css = (DOCS / 'assets/help.css').read_text(encoding='utf8')
        self.assertNotRegex(css, r'(?i)@import|https?://|url\(')

    def test_markdown_links_resolve_and_readme_ends_in_the_index(self):
        readme = SOURCE / 'README.md'
        for path in (readme, *(DOCS / name for name in GUIDES)):
            text = path.read_text(encoding='utf8')
            if path == readme:
                for label, url in README_REFERENCES.items():
                    link = f'[{label}]({url})'
                    self.assertEqual(text.count(link), 1)
                    text = text.replace(link, '', 1)
            if path.name == 'fitting.md':
                citation = f'[{MODEL_REFERENCE_LABEL}]({MODEL_REFERENCE})'
                self.assertEqual(text.count(citation), 1)
                text = text.replace(citation, '', 1)
            refs = re.findall(r'\]\(([^)]+)\)', text)
            refs += re.findall(r'(?:src|href)="([^"]+)"', text)
            for ref in refs:
                with self.subTest(path=path.name, reference=ref):
                    self.assert_local_link(path, ref)
        text = readme.read_text(encoding='utf8')
        self.assertTrue(text.startswith('> [!NOTE]\n> This draft README'))
        self.assertIn("'<path to ngspice_con.exe>'", text)
        self.assertNotIn('index.html', text)
        _, index = text.split('## Quick start\n', 1)
        self.assertTrue(all(line.startswith('|') for line in index.splitlines() if line))
        self.assertIn('| :---: | :---: |', index)
        self.assertCountEqual(re.findall(r'\]\(docs/([^)]+)\)', index), GUIDES)

        self.assertIn('[C-TIA](docs/example-ctia.md)', index)
        self.assertIn('Quick run from saved settings', index)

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
                    self.assertNotRegex(
                        text, r'0\.6\s*\u00b5m|352\.776|trimp_log018\.ini|c_tia_log018\.ini|5 Lowest IAP')
                    self.assertIn('ngspice / BSIM weighted RMS', text)

    def test_workflow_stages_and_checkpoints(self):
        workflows = (
            ('ctia', 'example-ctia.md',
             ('ctia-load', 'ctia-application', 'ctia-process', 'ctia-algorithmic', 'ctia-lut', 'verify'),
             ('Schematic configurations', 'Save and check', 'Algorithmic automation set-up',
              'Run summary', 'Use L range from algorithmic automation',
              'Select and verify this data point')),
            ('hearing-loop', 'example-hearing-loop.md',
             ('hearing-loop-load', 'hearing-loop-run', 'hearing-loop-verify'),
             ('Execute design', 'Run summary', 'five-point logarithmic scan',
              'then verify and plot manually')),
            ('fitting', 'fitting.md',
             ('fitting-parse', 'fitting-settings', 'fitting-confirm', 'fitting-results'),
             ('Read BSIM lib', 'Parse BSIM lib', 'Grid number', 'Transistors for fitting',
              'Start fitting', 'Fitting Preview', 'Confirm fitting', 'View fitting data',
              'View output lib', 'View fitting graph', 'EKV_log018_nch_TT.lib', 'lib/log018.ini')),
        )
        for slug, filename, stages, checkpoints in workflows:
            with self.subTest(workflow=slug):
                section = self.text.split(f'<section id="{slug}">', 1)[1].split('</section>', 1)[0]
                self.assertEqual(tuple(re.findall(r'<li id="([^"]+)">', section)), stages)
                md = (DOCS / filename).read_text(encoding='utf8')
                self.assertEqual(re.findall(r'^## (\d+)\. ', md, re.MULTILINE),
                                 [str(n) for n in range(1, len(stages) + 1)])
                if slug != 'fitting':
                    checkpoints += ('Lowest IAP [Algorithmic]', 'Verified data',
                                    'SLiCAP weighted spectrum', 'NGspice weighted spectrum',
                                    'Reference run: Lowest IAP')
                    self.assertIn('href="#fitting">fitting log018 nch / TT', section)
                    self.assertIn('[fitting log018 nch / TT](fitting.md)', md)
                for checkpoint in checkpoints:
                    self.assertIn(checkpoint, section)
                    self.assertIn(checkpoint, md)
                if slug == 'ctia':
                    html_lut = section.split('<li id="ctia-lut">', 1)[1].split('</li>', 1)[0]
                    md_lut = md.split('## 5. Explore the LUT design space', 1)[1].split('## 6.', 1)[0]
                    for lut in (re.sub(r'</?code>', '`', html_lut), md_lut):
                        for checkpoint in ('50 points/decade', '1,047,336',
                                           'W = `2e-6` to `1e-3` m', 'L = `1e-6` to `1e-5` m',
                                           'Ids = `1e-6` to `1e-3` A', '0.2–0.6 V',
                                           '3.60e-4 to 3.90e-4 V'):
                            self.assertIn(checkpoint, lut)
                if slug == 'fitting':
                    for guide in (section, md):
                        self.assertIn('used by both design examples', guide)
                        self.assertIn('180 nm CMOS deck using BSIM3 v3.2', guide)
                        self.assertNotRegex(guide, r'Historical fit|1\.434|0\.4711|redistribution terms')
        self.assertIn(('a', 'href', '#verify'), self.page.references)

    def test_figures_link_to_full_size_and_markdown_caps_width(self):
        self.assertCountEqual(
            [attrs['src'] for _, attrs in self.page.figure_images],
            [f'assets/{name}' for name in HELP_ASSETS],
        )
        for link, attrs in self.page.figure_images:
            self.assertEqual(link, attrs['src'])
            self.assertTrue(attrs['alt'].strip())
        for page, image in zip(GUIDES, (HELP_ASSETS[2], *HELP_ASSETS[:2]), strict=True):
            text = (DOCS / page).read_text(encoding='utf8')
            matches = re.findall(
                r'<p align="center">\s*<a href="([^"]+)"><img src="([^"]+)"'
                r' width="(\d+)" alt="([^"]+)"></a>\s*</p>\n\n([^\n]+)', text)
            expected = [f'assets/{image}'] + [
                f'assets/quick-start/{name}.png' for name in QUICK_START_PNGS[page]]
            self.assertCountEqual([src for _, src, _, _, _ in matches], expected, page)
            self.assertEqual(len(Page(text).images), len(matches), page)
            for link, src, width, alt, caption in matches:
                with self.subTest(page=page, image=src):
                    self.assertEqual(link, src)
                    self.assertTrue(alt.strip())
                    self.assertTrue(caption.strip())
                    if src == f'assets/{image}':
                        self.assertIn(int(width), range(650, 701))
                    else:
                        self.assertIn(int(width), range(1, 901))

    def test_png_figures_are_complete(self):
        markdown_screenshots = [
            attrs for name in GUIDES
            for attrs in Page((DOCS / name).read_text(encoding='utf8')).images
            if attrs['src'].startswith('assets/quick-start/')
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
                self.assertEqual(config['process']['bsim_lib'], 'lib/BSIM/log018.l')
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
                    for axis, bounds in (('w', (2e-6, 1e-3)), ('l', (1e-6, 1e-5)),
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
                    self.assertEqual(design.getfloat('scan_stop'), 21e-6)


if __name__ == '__main__':
    unittest.main()
