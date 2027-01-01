"""Order tags (app/core/orders/order_tags.py): who placed an order."""


def test_algo_tags_round_trip():
    from app.core.orders.order_tags import algo_key, algo_ref

    assert algo_ref("orb") == "algo:orb" and algo_key("algo:orb") == "orb"
    assert algo_key("manual:mcp") is None and algo_key(None) is None and algo_key("") is None
