from shopkit.pagination import paginate


def test_second_page_follows_first():
    assert paginate(list(range(1, 8)), 2, 3) == [4, 5, 6]


def test_pages_cover_every_item_once():
    items = list(range(1, 11))
    assert [x for p in range(1, 5) for x in paginate(items, p, 3)] == items
