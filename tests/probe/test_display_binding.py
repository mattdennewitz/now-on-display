"""Display evidence must bind to an identified work within the same record or exhibition."""

from datetime import date

import pytest
from parsel import Selector

from now_on_display.classify import _html_selector, classify
from now_on_display.strategy import enrich

URL = "https://civic.example/exhibitions/works"


def gallery_page(*, venue='<h2>12 Market Street</h2>', state='', extra='', dates='November 6 – December 19, 2026'):
    return f'''<!doctype html><html>
    <head><title>A. Painter - Blue Hour - Exhibitions - Civic Gallery</title></head>
    <body><div>
      <header><h1>A. Painter</h1><h2>Blue Hour</h2>{venue}<h3>{dates}</h3></header>
      {state}
      <section><h1>Installation Views</h1><p><strong>A. Painter</strong><br><em>Study zero</em>, 1973</p></section>
      <section><h1>Selected Works</h1><div>
        <p><strong>A. Painter</strong><br><em>Blue study</em>, 1975</p>
        <p><strong>A. Painter</strong><br><em>Blue study</em>, 1975</p>
        <p><strong>A. Painter</strong><br><em>Blue study</em>, 1976</p>
        <p>See <em>Related painting</em>, 1980, in our catalog.</p>
      </div></section>
      {extra}
    </div><footer><address>99 Park Avenue, Civic Gallery</address></footer></body></html>'''


def test_dated_gallery_header_applies_only_to_its_explicit_checklist():
    result = classify(URL, gallery_page().encode(), 'text/html')
    assert result.page_type == 'exhibition_detail'
    assert [(row.subject, row.assertion_type, row.venue) for row in result.claims] == [
        ('Blue study', 'exhibition', '12 Market Street'), ('Blue study', 'exhibition', '12 Market Street'),
    ]
    assert {row.quote[-4:] for row in result.claims} == {'1975', '1976'}
    assert all(row.start_date == date(2026, 11, 6) and row.end_date == date(2026, 12, 19)
               and row.physical and row.institution == 'Civic Gallery' for row in result.claims)
    assert any(item.quote == '12 Market Street' and item.subject == 'Blue study' for item in result.evidence)


@pytest.mark.parametrize('options', [
    {'venue': ''},
    {'venue': '<h2>12 Market Street</h2><h2>99 Park Avenue</h2>'},
    {'dates': 'December 19 – November 6, 2026'},
    {'state': '<meta itemprop="eventAttendanceMode" content="https://schema.org/OnlineEventAttendanceMode">'},
    {'state': '<meta itemprop="eventStatus" content="https://schema.org/EventCancelled">'},
    {'extra': '<section><h2>Selected Works</h2><p><strong>Someone else</strong><br><em>Elsewhere</em>, 1979</p></section>'},
])
def test_checklist_does_not_borrow_or_guess_physical_context(options):
    result = classify(URL, gallery_page(**options).encode(), 'text/html')
    assert not any(row.physical for row in result.claims)


@pytest.mark.parametrize('status, venue, expected', [
    ('Currently on view', 'Civic Gallery / Gallery 4', True),
    ('Currently on view', '', False),
    ('Not on view', 'Civic Gallery / Gallery 4', False),
    ('Online only', 'Civic Gallery / Gallery 4', False),
    ('', 'Civic Gallery / Gallery 4', False),
])
def test_labeled_object_location_needs_a_separate_explicit_positive_flag(status, venue, expected):
    location = f'<dt>Location</dt><dd>{venue}</dd>' if venue else ''
    body = f'''<main><h1>Blue study</h1><dl>
      <dt>Accession number</dt><dd>26.4</dd>
      <dt>Institution</dt><dd>Civic Gallery</dd>
      <dt>Current display status</dt><dd>{status}</dd>
      {location}
      </dl></main><footer><address>Civic Gallery, 99 Park Avenue</address></footer>'''
    result = classify('https://civic.example/object/26', body.encode(), 'text/html')
    positives = [row for row in result.claims if row.assertion_type == 'on_view' and row.physical]
    if expected:
        [claim] = positives
        assert (claim.subject, claim.venue, claim.quote) == ('Blue study', venue, status)
        assert claim.institution == 'Civic Gallery'
    else:
        assert positives == []
        assert not any(e.field == 'physical_location' and e.subject for e in result.evidence)


OBJECT = '<main><h1>Wind Study</h1>{identifier}{status}{extra}</main>'
OBJECT_ID = '<ul><li><span>Object number</span><span>W.32</span></li></ul>'


@pytest.mark.parametrize('status, venue', [
    ('<button type="button"><span class="badge">On display in 2.23</span></button>', '2.23'),
    ('<output role="status">Now on view in B-17</output>', 'B-17'),
    ('<span class="badge highlight">On display in Reading Room C.</span>', 'Reading Room C'),
    ('<button>Currently on public view</button><p>Room: 301</p>', '301'),
])
def test_visible_artwork_status_binds_to_one_record_and_resolves_to_its_source(status, venue):
    body = OBJECT.format(identifier=OBJECT_ID + '<dl><dt>Accession</dt><dd>W.32</dd></dl>', status=status, extra='')
    result = classify(URL, body.encode(), 'text/html')
    assert result.page_type == 'object_detail'
    [claim] = result.claims
    assert (claim.subject, claim.assertion_type, claim.venue, claim.physical) == ('Wind Study', 'on_view', venue, True)
    doc = Selector(text=body, type='html')
    assert claim.quote == doc.xpath(claim.location + '/descendant-or-self::*/text()').get()


@pytest.mark.parametrize('identifier, status, extra', [
    ('', '<button>On view in 401</button>', ''),
    (OBJECT_ID, '', '<p>Room: 401</p>'),
    (OBJECT_ID, '<button>On view</button>', ''),
    (OBJECT_ID, '<button>On view in the Gallery</button>', ''),
    (OBJECT_ID, '<button>On view in Gallery TBD</button>', ''),
    (OBJECT_ID, '<button>On view in 2026</button>', ''),
    (OBJECT_ID, '<nav><button>On view in 401</button></nav>', ''),
    (OBJECT_ID, '<div role="navigation"><button>On view in 401</button></div>', ''),
    (OBJECT_ID, '<div aria-hidden="true"><output>On view in 401</output></div>', ''),
    (OBJECT_ID, '<button style="display: none !important">On view in 401</button>', ''),
    (OBJECT_ID, '<section><h2>Another Work</h2><button>On view in 401</button></section>', ''),
    (OBJECT_ID, '<h2>Another Work</h2><p>Display status: On view in Gallery 401</p>', ''),
    (OBJECT_ID, '<button>On view</button><h2>Another Work</h2><p>Room: 401</p>', ''),
    (OBJECT_ID, '<button>On view in 401</button>', '<p>Object number: ZZ.1</p>'),
    (OBJECT_ID, '<button>On view in 401</button>', '<h1>Another Work</h1>'),
    (OBJECT_ID, '<button>On view in 401</button>', '<button>On view in 402</button>'),
    (OBJECT_ID, '<button>On view</button>', '<p>Gallery: 401</p><p>Display location: 402</p>'),
])
def test_unbound_or_ambiguous_badges_do_not_assert_physical_display(identifier, status, extra):
    body = OBJECT.format(identifier=identifier, status=status, extra=extra)
    result = classify(URL, body.encode(), 'text/html')
    assert not any(row.assertion_type == 'on_view' for row in result.claims)


def test_html5_repair_recovers_a_semantic_landmark_without_trusting_navigation():
    body = '''<!doctype html><html><body><nav><div>
      <h1>Menu object</h1><button>On view in 403</button></nav>
      <article role="main" id="record"><h1>Green Thread</h1>
        <svg><title>Object image</title></svg>
        <table><tr><th>Object number</th><td>GT.6</td></tr></table>
        <button>On view in 23</button>
      </article></body></html>'''
    native = Selector(text=body, type='html')
    assert native.xpath('//nav//article[@id="record"]')
    repaired = _html_selector(body, 'text/html')
    assert repaired.xpath('namespace-uri(/html)').get() == ''
    assert repaired.xpath('namespace-uri(//*[local-name()="svg"])').get() == 'http://www.w3.org/2000/svg'
    result = classify(URL, body.encode(), 'text/html')
    [claim] = result.claims
    assert (claim.subject, claim.venue) == ('Green Thread', '23')
    assert repaired.xpath(claim.location + '/text()').get() == claim.quote
    [identifier] = [q for q in result.evidence if q.field == 'stable_object_identifiers']
    assert '/tbody/' in identifier.location
    assert repaired.xpath(identifier.location + '/text()').get() == identifier.quote
    assert all(q.subject != 'Menu object' for q in result.evidence)


@pytest.mark.parametrize('body, mime', [
    ('<nav><article role="main"><h1>Wind Study</h1>'
     + OBJECT_ID + '<button>On view in 21</button></article></nav>', 'text/html'),
    ('<nav><div></nav><article><h1>Wind Study</h1>'
     + OBJECT_ID + '<button>On view in 21</button></article>', 'text/html'),
    ('<html xmlns="http://www.w3.org/1999/xhtml"><body><nav><div></nav><main><h1>Wind Study</h1>'
     + OBJECT_ID + '<button>On view in 21</button></main></body></html>', 'application/xhtml+xml'),
])
def test_navigation_is_not_whitelisted_and_xhtml_keeps_its_existing_parser(body, mime):
    assert not classify(URL, body.encode(), mime).claims


def exhibition_page(*, details='', state='', works='', title='Oblique Light'):
    return f'''<main><article>
      <section><header><h1>{title}</h1>{state}</header></section>
      {details}
      <section><header><h2>Works in this exhibition</h2></header>
      <ol>{works}</ol></section>
      <section><h2>Plan your visit</h2><p>Admission: Free</p></section>
    </article></main>'''


DATE_SECTION = '''<section><h2>Dates</h2><p>
    <time datetime="2026-12-12">Dec 12</time> through <time datetime="2026-12-14">Dec 14</time>
    </p></section>'''
VENUE_SECTION = '<section><h2>Venue</h2><p>Crossing Art Gallery</p></section>'
MEMBERS = '<li><cite>Broken Dusk</cite>, 1984</li><li>Rising Current</li>'


def test_labeled_event_sections_bind_a_checklist_with_inclusive_dates():
    body = exhibition_page(details=DATE_SECTION + VENUE_SECTION, works=MEMBERS + '''
        <li><cite>Oblique Light</cite></li>
        <li><cite>Gallery Admission</cite></li>
        <li><cite>Static Form</cite><span>Sold</span></li>
        <li><cite>Dark Form</cite><meta itemprop="availability" content="https://schema.org/SoldOut"></li>
        <li hidden>Another Work</li>''')
    result = classify(URL, body.encode(), 'text/html')
    claims = [row for row in result.claims if row.subject_type == 'artwork']
    assert result.page_type == 'exhibition_detail'
    assert [row.subject for row in claims] == ['Broken Dusk', 'Rising Current']
    assert all(row.venue == 'Crossing Art Gallery' and row.physical for row in claims)
    assert all((row.start_date, row.end_date) == (date(2026, 12, 12), date(2026, 12, 14)) for row in claims)
    doc = Selector(text=body, type='html')
    for claim in claims:
        assert doc.xpath(claim.location + '/text()').get() == claim.quote
    for capture, applies in [('2026-12-11', False), ('2026-12-12', True), ('2026-12-14', True), ('2026-12-15', False)]:
        evidence = enrich({'entry_url': URL, 'institutions': [{'name': 'Crossing Art Gallery', 'id': 'gallery'}],
                           'pages': {URL: {'classification': result.model_dump(mode='json'), 'captured_at': capture}}})
        assert {row['positive_display_assertion'] for row in evidence['claims'] if row['subject_type'] == 'artwork'} == {applies}


def test_exhibition_microdata_binds_explicit_members_and_a_named_place():
    body = '''<article itemscope itemtype="https://schema.org/ExhibitionEvent">
        <h1>Ribbons of Light</h1>
        <time itemprop="startDate" datetime="2027-01-07">January 7</time>
        <meta itemprop="endDate" content="2027-01-07">
        <div itemprop="location" itemscope itemtype="https://schema.org/Place">
          <span itemprop="name">The Lantern</span>
          <span itemprop="streetAddress">12 Market Street</span>
        </div>
        <div itemprop="workFeatured" itemscope itemtype="https://schema.org/VisualArtwork">
          <strong itemprop="name">River I</strong>
        </div>
        <aside><span itemprop="workFeatured">Related Study</span></aside>
      </article>'''
    result = classify(URL, body.encode(), 'text/html')
    [work] = [row for row in result.claims if row.subject_type == 'artwork']
    assert (work.subject, work.venue, work.start_date, work.end_date) == (
        'River I', 'The Lantern', date(2027, 1, 7), date(2027, 1, 7),
    )
    assert work.physical


@pytest.mark.parametrize('details, state, works', [
    (DATE_SECTION, '', MEMBERS),
    (VENUE_SECTION, '', MEMBERS),
    (DATE_SECTION + VENUE_SECTION.replace('</p>', '</p><p>North Gallery</p>'), '', MEMBERS),
    (DATE_SECTION + VENUE_SECTION.replace('Crossing Art Gallery', 'North Hall and East Hall'), '', MEMBERS),
    (DATE_SECTION + VENUE_SECTION.replace('Crossing Art Gallery', '40 and 50 Oak Street'), '', MEMBERS),
    (DATE_SECTION.replace('2026-12-12', '2026-12-16') + VENUE_SECTION, '', MEMBERS),
    (DATE_SECTION.replace('2026-12-12', '2026-02-31') + VENUE_SECTION, '', MEMBERS),
    (DATE_SECTION + VENUE_SECTION + '<p>Start date: 2026-12-01</p>', '', MEMBERS),
    (DATE_SECTION + VENUE_SECTION, '<p>Exhibition status: cancelled</p>', MEMBERS),
    (DATE_SECTION + VENUE_SECTION, '<link itemprop="eventStatus" href="https://schema.org/EventMovedOnline">', MEMBERS),
    (DATE_SECTION + VENUE_SECTION, '<p role="status">Exhibition postponed</p>', MEMBERS),
    (DATE_SECTION + VENUE_SECTION + '<p>This exhibition has been cancelled.</p>', '', MEMBERS),
    (DATE_SECTION + VENUE_SECTION, '''<script type="application/ld+json">
        {"@type":"ExhibitionEvent","name":"Oblique Light","eventStatus":"https://schema.org/EventCancelled"}
        </script>''', MEMBERS),
    (DATE_SECTION + VENUE_SECTION, '', '<li>Free Admission</li><li>Reserve Tickets</li>'),
    (DATE_SECTION + VENUE_SECTION, '', '<li><cite>Wind Study</cite> Sold</li>'),
])
def test_unbound_dates_venues_cancelled_events_and_inventory_emit_no_physical_work(details, state, works):
    result = classify(URL, exhibition_page(details=details, state=state, works=works).encode(), 'text/html')
    assert not any(row.subject_type == 'artwork' and row.physical for row in result.claims)
