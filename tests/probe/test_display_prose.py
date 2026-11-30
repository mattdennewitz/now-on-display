from datetime import date

import pytest
from parsel import Selector

from now_on_display.classify import classify
from now_on_display.strategy import enrich


EXHIBIT = 'https://civic.example/exhibitions/night-shapes'
PROSE = 'Night Shapes brings together three works—Ochre Form (1982) on loan from Centre X, Light Study (1993), and East Window (2004)—for the first time.'
VENUE = 'Night Shapes is located on the second floor of the Foundation.'


def article(*, prose=PROSE, venue=VENUE, extra='', dates='November 8, 2026 – February 3, 2027'):
    return f'''<html><head><title>Night Shapes — Civic and Regional Foundation</title>
    <meta property="og:site_name" content="Civic and Regional Foundation"></head><body>
    <main><article><section><h3>Night Shapes</h3><p>{dates}</p>
    <p>{prose}</p><p>{venue}</p>{extra}</section>
    <section><p>Related piece: Basin (1980).</p></section></article></main>
    <footer><address>Civic and Regional Foundation, 12 Market Street</address></footer></body></html>'''


def test_prose_binds_each_named_work_to_the_same_dated_event():
    parsed = classify(EXHIBIT, article().encode(), 'text/html')
    assert parsed.page_type == 'exhibition_detail'
    assert [c.subject for c in parsed.claims] == ['Ochre Form', 'Light Study', 'East Window']
    assert all(c.physical and c.assertion_type == 'exhibition' and c.quote == PROSE
               and c.venue == 'Civic and Regional Foundation, second floor'
               and c.start_date == date(2026, 11, 8) and c.end_date == date(2027, 2, 3) for c in parsed.claims)
    evidence = enrich({'entry_url': EXHIBIT, 'institutions': [{'name': 'Civic & Regional Foundation', 'id': 'civic'}],
                      'pages': {EXHIBIT: {'classification': parsed.model_dump(mode='json'), 'captured_at': '2026-11-21'}}})
    assert {c['institution_id'] for c in evidence['claims']} == {'civic'}
    assert all(c['positive_display_assertion'] for c in evidence['claims'])


@pytest.mark.parametrize('options', [
    {'prose': PROSE.replace('brings together', 'does not bring together')},
    {'prose': PROSE.replace('for the first time', 'but only in the catalogue')},
    {'prose': PROSE.replace('three works', 'four works')},
    {'venue': 'A Different Show is located on the second floor of the Foundation.'},
    {'venue': 'Night Shapes is located on the second floor of the Other Museum.'},
    {'venue': ''},
    {'dates': 'November 8 – February 3, 2027'},
    {'extra': '<p>November 19, 2026 – February 3, 2027</p>'},
    {'extra': '<meta itemprop="eventAttendanceMode" content="https://schema.org/OnlineEventAttendanceMode">'},
    {'extra': '<script type="application/ld+json">{"@context":"https://schema.org","@type":"ExhibitionEvent","name":"Night Shapes","eventStatus":"https://schema.org/EventPostponed"}</script>'},
])
def test_prose_refuses_incomplete_or_conflicting_event_bindings(options):
    parsed = classify(EXHIBIT, article(**options).encode(), 'text/html')
    assert not [c for c in parsed.claims if c.physical and c.subject_type == 'artwork']


def collection(*, heading='Artworks collection now on show', title='CR | Civic Regional Museum - C.R.', status=''):
    return f'''<html><head><title>{title}</title><meta property="og:site_name" content="CR"></head><body>
    <div><div><div><h2>{heading}</h2></div><hr></div><div>{status}
      <a href="/artworks/ochre"><img alt="Ochre Form"></a>
      <a href="/artworks/ochre"><span class="italic">Ochre Form</span><span>Painter</span></a>
      <a href="/artworks/light"><em>Light Study</em></a>
      <a href="https://elsewhere.example/artworks/loan"><i>Third-party Work</i></a>
      <a href="/shop/replica"><i>Replica</i></a>
    </div><h2>From the archive</h2><div><a href="/artworks/archived"><em>Past Work</em></a></div></div>
    </body></html>'''


def test_on_show_heading_binds_only_the_immediately_associated_object_records():
    body = collection()
    parsed = classify('https://civic.example/en', body.encode(), 'text/html')
    assert parsed.page_type == 'collection_index'
    assert [(c.subject, c.institution, c.assertion_type) for c in parsed.claims] == [
        ('Ochre Form', 'C.R.', 'on_view'), ('Light Study', 'C.R.', 'on_view'),
    ]
    doc = Selector(text=body)
    for claim in parsed.claims:
        assert claim.physical and claim.start_date is None and claim.end_date is None
        heading, link = doc.xpath(claim.location)
        assert heading.xpath('string(.)').get() == 'Artworks collection now on show'
        assert claim.subject in link.xpath('string(.)').get()
        assert 'Artworks collection now on show' in claim.quote


@pytest.mark.parametrize('path, options', [
    ('/en', {'heading': 'Artworks collection'}),
    ('/en', {'heading': 'Artworks not on show'}),
    ('/en', {'title': 'CR | online museum - C.R.'}),
    ('/en', {'status': '<p>Available only in this online exhibition.</p>'}),
    ('/en', {'title': 'CR | Civic Regional Magazine - C.R.'}),
    ('/news/last-year', {}),
])
def test_collection_does_not_infer_current_physical_display_from_nearby_cards(path, options):
    assert not classify('https://civic.example'+path, collection(**options).encode(), 'text/html').claims
