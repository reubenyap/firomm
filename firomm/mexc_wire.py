"""Public-only subset of https://github.com/mexcdevelop/websocket-proto.

Build the three public wire schemas from their documented field numbers. No
account, order, or other market message has a descriptor in this pool.
"""

from google.protobuf.descriptor_pb2 import FieldDescriptorProto as Field
from google.protobuf.descriptor_pb2 import FileDescriptorProto
from google.protobuf.descriptor_pool import DescriptorPool
from google.protobuf.message import DecodeError
from google.protobuf.message_factory import GetMessageClass

SYMBOL = "FIROUSDT"
DEPTH = f"spot@public.aggre.depth.v3.api.pb@100ms@{SYMBOL}"
DEALS = f"spot@public.aggre.deals.v3.api.pb@100ms@{SYMBOL}"
MAX_FRAME = 128 * 1024


def _public_wrapper():
    schema = FileDescriptorProto(name="mexc_public.proto", syntax="proto3")
    string, int64 = Field.TYPE_STRING, Field.TYPE_INT64

    def message(name, *fields):
        msg = schema.message_type.add(name=name)
        for number, key, kind in fields:
            field = msg.field.add(number=number, name=key)
            if isinstance(kind, str):
                field.type = Field.TYPE_MESSAGE
                field.type_name = kind.removesuffix("[]")
                if kind.endswith("[]"):
                    field.label = Field.LABEL_REPEATED
            else:
                field.type = kind

    price, qty = (1, "price", string), (2, "quantity", string)
    message("Level", price, qty)
    message(
        "Depth",
        (1, "asks", "Level[]"),
        (2, "bids", "Level[]"),
        (3, "eventType", string),
        (4, "fromVersion", string),
        (5, "toVersion", string),
        (6, "lastOrderCreateTime", int64),
    )
    message(
        "TradePrint",
        price,
        qty,
        (3, "tradeType", Field.TYPE_INT32),
        (4, "time", int64),
        (5, "tradeId", string),
    )
    message("Deals", (1, "deals", "TradePrint[]"), (2, "eventType", string))
    message(
        "PublicPush",
        (1, "channel", string),
        (3, "symbol", string),
        (4, "symbolId", string),
        (5, "createTime", int64),
        (6, "sendTime", int64),
        (313, "publicAggreDepths", "Depth"),
        (314, "publicAggreDeals", "Deals"),
    )
    desc = DescriptorPool().Add(schema)
    return GetMessageClass(desc.message_types_by_name["PublicPush"])


PublicPush = _public_wrapper()


def decode(raw: bytes):
    if not isinstance(raw, bytes) or not 0 < len(raw) <= MAX_FRAME:
        raise ValueError("Invalid MEXC frame size")
    try:
        push = PublicPush.FromString(raw)
    except DecodeError as exc:
        raise ValueError("Malformed MEXC Protobuf") from exc
    # The trade stream docs include a version that isn't part of the
    # published Deals schema. Ignore such metadata only inside that body.
    if push.HasField("publicAggreDeals"):
        push.publicAggreDeals.DiscardUnknownFields()
    size = push.ByteSize()
    push.DiscardUnknownFields()
    if (
        push.ByteSize() != size
        or push.symbol != SYMBOL
        or push.channel not in (DEPTH, DEALS)
        or push.HasField("publicAggreDepths") != (push.channel == DEPTH)
        or push.HasField("publicAggreDeals") != (push.channel == DEALS)
        or push.sendTime <= 0
    ):
        raise ValueError("Unexpected MEXC message")
    body = push.publicAggreDepths if push.channel == DEPTH else push.publicAggreDeals
    if body.eventType and body.eventType != push.channel.rsplit("@", 1)[0]:
        raise ValueError("Unexpected MEXC event type")
    return push


def depth_frame(push):
    delta = push.publicAggreDepths
    if not 0 < len(delta.bids) + len(delta.asks) <= 5000:
        raise ValueError("Empty or excessive MEXC update")
    return {
        "channel": push.channel,
        "symbol": push.symbol,
        "sendTime": push.sendTime,
        "publicAggreDepths": {
            "fromVersion": delta.fromVersion,
            "toVersion": delta.toVersion,
            "bids": [{"price": r.price, "quantity": r.quantity} for r in delta.bids],
            "asks": [{"price": r.price, "quantity": r.quantity} for r in delta.asks],
        },
    }
