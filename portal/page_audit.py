"""The landing page, taken apart before anybody writes new copy for it.

Round 82 (Jefe), supplying the protocol: a forensic, element by element
analysis across copy and structural hierarchy, asset and visual intent,
technical and code architecture, and conversion dynamics, and the instruction
to feed it raw HTML rather than text so it can see heading tags, alt text and
DOM order.

That instruction is the important one and it decides how this is built. Half of
his four pillars are FACTS about the document. How many H1s there are, whether
the headings skip a level, which images carry alt text, what every button
actually says, whether a form labels its fields, where the first call to action
sits in the DOM: all of that is readable and none of it needs a model. The
other half, what psychological job an asset performs and where the friction is,
is judgement.

So this module reads the facts, and only the facts. The inventory it returns is
what the page contains, counted. The model is then asked to explain the job
each element does and to name the friction, against an inventory it cannot
misremember, and its answers are labelled as its reading rather than merged
into the count.
"""
import re
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

CTA_WORDS = ('start', 'get', 'book', 'call', 'buy', 'shop', 'try', 'claim',
             'apply', 'join', 'download', 'schedule', 'request', 'sign up',
             'signup', 'subscribe', 'order', 'check', 'see if', 'find out',
             'contact', 'quote', 'demo', 'free')
TRUST_WORDS = ('guarantee', 'refund', 'money back', 'secure', 'privacy',
               'no credit card', 'cancel anytime', 'trusted', 'certified',
               'licensed', 'insured', 'award', 'rated', 'reviews', 'testimonial')
VAGUE_ALT = ('image', 'photo', 'picture', 'img', 'graphic', 'logo', 'banner',
             'icon', 'untitled', '')

# The sections his protocol asks the narrative to be mapped against.
SECTIONS = (
    ('hero', ('hero', 'masthead', 'banner', 'jumbotron', 'above-fold')),
    ('value', ('value', 'benefit', 'why', 'intro', 'lead')),
    ('features', ('feature', 'what-you-get', 'included', 'services', 'product')),
    ('proof', ('proof', 'testimonial', 'review', 'logos', 'clients', 'case',
               'results', 'press', 'trusted')),
    ('objections', ('objection', 'compare', 'comparison', 'guarantee',
                    'risk', 'concern')),
    ('cta', ('cta', 'call-to-action', 'signup', 'sign-up', 'get-started',
             'contact', 'book', 'form')),
    ('faq', ('faq', 'question', 'accordion')),
    ('footer', ('footer', 'colophon')),
)


class _Reader(HTMLParser):
    def __init__(self, base):
        super().__init__(convert_charrefs=True)
        self.base = base
        self.title = ''
        self.meta = {}
        self.headings = []
        self.images = []
        self.links = []
        self.buttons = []
        self.forms = []
        self.labels = []
        self.landmarks = []
        self.iframes = []
        self.videos = []
        self.words = 0
        self.order = 0
        self._stack = []
        self._collect = None
        self._buffer = []
        self._parents = []
        self._current_form = None

    # ---- helpers ---------------------------------------------------------
    def _attr(self, attrs, name):
        for key, value in attrs:
            if key.lower() == name:
                return (value or '').strip()
        return ''

    def _open(self, kind, attrs):
        self.order += 1
        if self._collect:
            self._parents.append((self._collect, self._buffer))
        self._collect = kind
        self._buffer = []
        return {'order': self.order,
                'id': self._attr(attrs, 'id'),
                'class': self._attr(attrs, 'class')}

    def _close(self, sink, record):
        record['text'] = re.sub(r'\s+', ' ', ''.join(self._buffer)).strip()
        self._collect, self._buffer = self._parents.pop() if self._parents else (None, [])
        sink.append(record)

    # ---- the document ----------------------------------------------------
    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag not in ('area','base','br','col','embed','hr','img','input','link','meta','param','source','track','wbr'):
            self._stack.append(tag)
        if tag == 'title' and ('svg' in self._stack or self.title
                               or self._collect):
            # An icon's <title> (inline SVG) is not the page title and must
            # not drop the link, button or heading it sits in.
            pass
        elif tag == 'title':
            self._pending_title = True
            self._collect, self._buffer = 'title', []
        elif tag == 'meta':
            name = (self._attr(attrs, 'name')
                    or self._attr(attrs, 'property')).lower()
            if name:
                self.meta[name] = self._attr(attrs, 'content')
        elif tag in ('h1', 'h2', 'h3', 'h4', 'h5', 'h6'):
            self._heading = self._open('heading', attrs)
            self._heading['level'] = int(tag[1])
        elif tag == 'img':
            self.order += 1
            src = self._attr(attrs, 'src') or self._attr(attrs, 'data-src')
            self.images.append({
                'order': self.order,
                'src': urljoin(self.base, src) if src else '',
                'alt': self._attr(attrs, 'alt'),
                'has_alt': any(k.lower() == 'alt' for k, _ in attrs),
                'width': self._attr(attrs, 'width'),
                'height': self._attr(attrs, 'height'),
                'loading': self._attr(attrs, 'loading')})
        elif tag in ('video', 'iframe'):
            self.order += 1
            src = self._attr(attrs, 'src')
            entry = {'order': self.order, 'src': src,
                     'title': self._attr(attrs, 'title')}
            (self.videos if tag == 'video' else self.iframes).append(entry)
        elif tag == 'a':
            self._link = self._open('link', attrs)
            href = self._attr(attrs, 'href')
            self._link['href'] = urljoin(self.base, href) if href else ''
            self._link['raw_href'] = href
        elif tag == 'button':
            self._button = self._open('button', attrs)
            self._button['type'] = self._attr(attrs, 'type') or 'submit'
        elif tag == 'input':
            kind = (self._attr(attrs, 'type') or 'text').lower()
            self.order += 1
            entry = {'order': self.order, 'type': kind,
                     'name': self._attr(attrs, 'name'),
                     'id': self._attr(attrs, 'id'),
                     'placeholder': self._attr(attrs, 'placeholder'),
                     'required': any(k.lower() == 'required' for k, _ in attrs),
                     'aria_label': self._attr(attrs, 'aria-label') or ('Wrapping label' if 'label' in self._stack else ''),
                     'value': self._attr(attrs, 'value')}
            if kind in ('submit', 'button'):
                entry['text'] = entry['value']
                self.buttons.append(entry)
            elif self._current_form is not None:
                self._current_form['fields'].append(entry)
            else:
                self.forms.append({'order': self.order, 'action': '',
                                   'method': '', 'outside_form': True,
                                   'fields': [entry], 'labels': []})
        elif tag in ('select', 'textarea'):
            self.order += 1
            entry = {
                'order': self.order, 'type': tag,
                'name': self._attr(attrs, 'name'),
                'id': self._attr(attrs, 'id'),
                'required': any(k.lower() == 'required' for k, _ in attrs),
                'aria_label': self._attr(attrs, 'aria-label') or ('Wrapping label' if 'label' in self._stack else '')}
            if self._current_form is not None:
                self._current_form['fields'].append(entry)
            else:
                self.forms.append({'order': self.order, 'action': '',
                                   'method': '', 'outside_form': True,
                                   'fields': [entry], 'labels': []})
        elif tag == 'form':
            self.order += 1
            self.forms.append({'order': self.order,
                               'action': self._attr(attrs, 'action'),
                               'method': (self._attr(attrs, 'method')
                                          or 'get').lower(),
                               'fields': [], 'labels': []})
            self._current_form = self.forms[-1]
        elif tag == 'label':
            self._label = {'for': self._attr(attrs, 'for')}
            self._label_form = self._current_form
            if self._collect:
                self._parents.append((self._collect, self._buffer))
            self._collect, self._buffer = 'label', []
        elif tag in ('section', 'header', 'footer', 'main', 'nav', 'aside',
                     'article', 'div'):
            ident = (self._attr(attrs, 'id') + ' '
                     + self._attr(attrs, 'class')).lower()
            named = [name for name, words in SECTIONS
                     if any(w in ident for w in words)]
            if named or tag in ('section', 'header', 'footer', 'main', 'nav'):
                self.order += 1
                self.landmarks.append({'order': self.order, 'tag': tag,
                                       'id': self._attr(attrs, 'id'),
                                       'class': self._attr(attrs, 'class'),
                                       'section': named[0] if named else ''})

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag == 'form':
            self._current_form = None
        if self._stack and tag in self._stack:
            while self._stack and self._stack.pop() != tag:
                pass
        if tag == 'title' and self._collect == 'title':
            self.title = re.sub(r'\s+', ' ', ''.join(self._buffer)).strip()
            self._collect, self._buffer = None, []
        elif tag in ('h1', 'h2', 'h3', 'h4', 'h5', 'h6') \
                and self._collect == 'heading':
            self._close(self.headings, self._heading)
        elif tag == 'a' and self._collect == 'link':
            self._close(self.links, self._link)
        elif tag == 'button' and self._collect == 'button':
            self._close(self.buttons, self._button)
        elif tag == 'label' and self._collect == 'label':
            self._label['text'] = re.sub(r'\s+', ' ',
                                         ''.join(self._buffer)).strip()
            self.labels.append(self._label)
            if self._label_form is not None:
                self._label_form['labels'].append(self._label)
            self._collect, self._buffer = self._parents.pop() if self._parents else (None, [])

    def handle_data(self, data):
        if set(self._stack) & {'script', 'style', 'noscript'}:
            return
        if self._collect:
            self._buffer.append(data)
        for _, buffer in self._parents:
            buffer.append(data)
        if not set(self._stack) & {'script', 'style', 'noscript'}:
            self.words += len(data.split())


def _cta_like(text):
    low = (text or '').lower()
    return any(word in low for word in CTA_WORDS)


def inventory(raw, url=''):
    """Every element on the page and what the document says about it.

    Counted, not judged. Nothing in here is an opinion.
    """
    reader = _Reader(url)
    reader.feed(str(raw or ''))
    reader.close()

    headings = reader.headings
    levels = [h['level'] for h in headings]
    skips = []
    last = 0
    for h in headings:
        if last and h['level'] > last + 1:
            skips.append({'after_h%d' % last: h['text'][:80],
                          'jumped_to': 'h%d' % h['level']})
        last = h['level']

    ctas = [b for b in reader.buttons if b.get('text')]
    cta_links = [l for l in reader.links
                 if _cta_like(l.get('text')) and l.get('text')]
    first_cta = min([b['order'] for b in ctas] + [l['order'] for l in cta_links]
                    or [0])

    labelled = set()
    ids = {f.get('id') for form in reader.forms for f in form['fields']
           if f.get('id')}
    for label in reader.labels:
        if label.get('for') in ids:
            labelled.add(label['for'])
    unlabelled = [f for form in reader.forms for f in form['fields']
                  if f.get('type') not in ('hidden', 'submit', 'button')
                  and not f.get('aria_label') and f.get('id') not in labelled]

    page_text = ' '.join(h['text'] for h in headings) + ' ' \
        + ' '.join(b.get('text', '') for b in reader.buttons)
    trust = sorted({w for w in TRUST_WORDS if w in (raw or '').lower()})

    return {
        'title': reader.title,
        'meta_description': reader.meta.get('description', ''),
        'meta': {k: v for k, v in reader.meta.items()
                 if k in ('description', 'og:title', 'og:description',
                          'robots', 'viewport')},
        'headings': [{'level': h['level'], 'text': h['text'][:200],
                      'order': h['order']} for h in headings],
        'h1': [h['text'] for h in headings if h['level'] == 1],
        'heading_skips': skips,
        'images': [{'src': i['src'][-120:], 'alt': i['alt'][:160],
                    'has_alt': i['has_alt'], 'order': i['order'],
                    'vague_alt': i['alt'].strip().lower() in VAGUE_ALT}
                   for i in reader.images],
        'images_without_alt': sum(1 for i in reader.images if not i['has_alt']),
        'images_with_vague_alt': sum(
            1 for i in reader.images
            if i['has_alt'] and i['alt'].strip().lower() in VAGUE_ALT),
        'videos': reader.videos, 'iframes': reader.iframes,
        'buttons': [{'text': b.get('text', '')[:120], 'order': b['order'],
                     'type': b.get('type', '')} for b in ctas],
        'cta_links': [{'text': l['text'][:120], 'href': l['href'][:200],
                       'order': l['order']} for l in cta_links][:40],
        'first_cta_order': first_cta,
        'element_count': reader.order,
        'first_cta_position': (round(first_cta / reader.order, 3)
                               if reader.order and first_cta else None),
        'forms': [{'action': f['action'][:200], 'method': f['method'],
                   'field_count': len([x for x in f['fields']
                                       if x.get('type') != 'hidden']),
                   'required_count': sum(1 for x in f['fields']
                                         if x.get('required')),
                   'fields': [{'type': x.get('type'), 'name': x.get('name'),
                               'placeholder': x.get('placeholder', '')[:60],
                               'required': x.get('required')}
                              for x in f['fields'] if x.get('type') != 'hidden']}
                  for f in reader.forms],
        'unlabelled_fields': [{'type': f.get('type'), 'name': f.get('name'),
                               'placeholder': f.get('placeholder', '')[:60]}
                              for f in unlabelled],
        'sections': [{'section': l['section'] or l['tag'], 'tag': l['tag'],
                      'id': l['id'][:60], 'order': l['order']}
                     for l in reader.landmarks if l['section']][:40],
        'sections_found': sorted({l['section'] for l in reader.landmarks
                                  if l['section']}),
        'sections_missing': [name for name, _ in SECTIONS
                             if name not in {l['section']
                                             for l in reader.landmarks}],
        'trust_signals': trust,
        'word_count': reader.words,
        'link_count': len(reader.links),
        'cta_text_sample': [b.get('text', '') for b in ctas][:10],
        'source': 'Counted from the page’s own HTML. Every figure here is '
                  'read from the document, not judged.',
    }


def findings(inv):
    """The technical faults that are simply true, stated as such.

    His pillar three asks for code level friction. Some of that is a matter of
    taste and belongs to the model. This part is not: a page with no H1, or
    four of them, or a form whose fields carry no labels, is not a judgement
    call.
    """
    out = []
    h1 = inv.get('h1') or []
    if not h1:
        out.append({'id': 'no_h1', 'severity': 'high',
                    'fact': 'This page has no H1.',
                    'why': 'The H1 is the one heading that tells a reader and '
                           'a crawler what the page is for. A page without one '
                           'is asking both to guess.'})
    elif len(h1) > 1:
        out.append({'id': 'many_h1', 'severity': 'medium',
                    'fact': f'This page has {len(h1)} H1 headings: '
                            + '; '.join(t[:60] for t in h1[:4]) + '.',
                    'why': 'More than one H1 means the page makes more than '
                           'one primary claim, and the reader picks.'})
    if inv.get('heading_skips'):
        out.append({'id': 'heading_skips', 'severity': 'low',
                    'fact': f'The heading order skips a level '
                            f'{len(inv["heading_skips"])} time(s).',
                    'why': 'A skipped level breaks the outline the page is '
                           'claiming to have.'})
    missing = inv.get('images_without_alt') or 0
    vague = inv.get('images_with_vague_alt') or 0
    if missing or vague:
        out.append({'id': 'image_alt', 'severity': 'medium',
                    'fact': f'{missing} image(s) carry no alt attribute and '
                            f'{vague} carry a placeholder one.',
                    'why': 'Alt text is what the image says when it does not '
                           'load and what a screen reader reads. An asset with '
                           'no alt is doing no work for those readers.'})
    if not inv.get('buttons') and not inv.get('cta_links'):
        out.append({'id': 'no_cta', 'severity': 'high',
                    'fact': 'No button and no link on this page reads as a '
                            'call to action.',
                    'why': 'A landing page with nothing to click is a page '
                           'that cannot convert.'})
    position = inv.get('first_cta_position')
    if position is not None and position > 0.5:
        out.append({'id': 'late_cta', 'severity': 'medium',
                    'fact': 'The first call to action sits '
                            f'{int(position * 100)}% of the way down the '
                            'document.',
                    'why': 'Position in the document is not position on the '
                           'screen, but a first action that far down usually '
                           'is below the fold.'})
    for form in inv.get('forms') or []:
        if form['field_count'] > 6:
            out.append({'id': 'long_form', 'severity': 'medium',
                        'fact': f'A form asks for {form["field_count"]} fields,'
                                f' {form["required_count"]} of them required.',
                        'why': 'Every field is a reason to leave. This is a '
                               'count, not a verdict on which ones matter.'})
    if inv.get('unlabelled_fields'):
        out.append({'id': 'unlabelled', 'severity': 'medium',
                    'fact': f'{len(inv["unlabelled_fields"])} form field(s) '
                            'have no label and no aria-label.',
                    'why': 'A placeholder disappears as soon as somebody types. '
                           'A field with only a placeholder is a field nobody '
                           'can check their own answer against.'})
    if not inv.get('meta_description'):
        out.append({'id': 'no_meta', 'severity': 'low',
                    'fact': 'This page has no meta description.',
                    'why': 'Search results fall back to whatever text is '
                           'nearest the top, which is rarely the argument.'})
    if not inv.get('trust_signals'):
        out.append({'id': 'no_trust', 'severity': 'medium',
                    'fact': 'No guarantee, refund, privacy or review language '
                            'appears anywhere in the page source.',
                    'why': 'Nothing on the page answers "what happens if this '
                           'goes wrong".'})
    words = inv.get('word_count') or 0
    if words < 120:
        out.append({'id': 'thin', 'severity': 'medium',
                    'fact': f'The page carries about {words} words.',
                    'why': 'Most of the argument is either in images or is not '
                           'being made.'})
    return out
