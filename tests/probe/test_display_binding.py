"""Display evidence must bind to an identified work within the same record or exhibition."""

from datetime import date

import pytest

from now_on_display.classify import classify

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
