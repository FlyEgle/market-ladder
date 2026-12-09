import datetime as dt
import hashlib
import os
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from market_ladder.feeds import eltdx_adapter as adapter, market
from market_ladder.review import close_inputs


def file_bytes():
    return (bytes(384) + struct.pack("<H",1) + b"test".ljust(9,b"\0") + struct.pack("<HH",1,1)
            + b"600000\0" + bytes(399*7))


def resources(payload):
    api=Mock()
    api.block_meta.return_value=SimpleNamespace(size=len(payload),md5=hashlib.md5(payload).hexdigest())
    api.download_file.return_value=payload
    return api


class ConceptTransport(unittest.TestCase):
    def test_tries_next_node_on_invalid_contents_and_archives_original_schema(self):
        bad,good=Mock(),Mock()
        payload=file_bytes()
        bad.resources=resources(payload.replace(b"600000",b"bad!!!"))
        good.resources=resources(payload)
        sdk,hosts=Mock(),Mock()
        hosts.load_server_hosts.return_value=["bad","good"]
        hosts.load_money_flow_hosts.return_value=[]
        hosts.probe_hosts.return_value=[SimpleNamespace(host=h,ok=True,latency_ms=i)
                                       for i,h in enumerate(("bad","good"))]
        sdk.Client.from_hosts.side_effect=[bad,good]
        with (tempfile.TemporaryDirectory() as tmp,
              patch.dict(sys.modules,{"eltdx":sdk,"eltdx.hosts":hosts}),
              patch.dict(os.environ,MARKET_LADDER_TDX_ENGINE="eltdx")):
            p=Path(tmp)
            frame,_=close_inputs.read_concepts(None,p,None,dt.date(2026,12,9))
            self.assertEqual(frame.to_dict("records"),[{"blockname":"test","code":"600000"}])
            self.assertEqual((p/"concept-verified-2026-12-09.json").read_text(),
                             '[{"blockname":"test","code":"600000"}]')
            expected,day=close_inputs.prior_concepts(p,dt.date(2026,12,10))
            self.assertEqual(day,"2026-12-09")
            self.assertEqual(frame.to_dict("records"),expected.to_dict("records"))
        for n in (bad,good):
            n.resources.download_file.assert_called_once_with("block_gn.dat",max_bytes=8000001,chunk_size=60000)
            n.close.assert_called_once()

    def test_header_oversize_checksum_and_length_are_rejected(self):
        for payload, size, md5 in [(file_bytes(),8_000_001,""),(file_bytes(),400,""),
                                   (file_bytes(),len(file_bytes()),"1"*32),(bytes(386),386,"")]:
            n=Mock()
            n.resources=resources(payload)
            n.resources.block_meta.return_value=SimpleNamespace(size=size,md5=md5)
            with self.assertRaises(ValueError):
                adapter.EltdxClient(n,"t").concepts()

    def test_native_exhaustion_uses_legacy_and_older_verified_file(self):
        payload=file_bytes()
        frame=market.parse_concepts(payload)
        with (tempfile.TemporaryDirectory() as tmp,
              patch.dict(os.environ,MARKET_LADDER_TDX_ENGINE="eltdx"),
              patch.object(adapter,"connect_concepts",return_value=(None,None)),
              patch.object(market,"local_tdx",return_value=(Mock(),[("old","old",7709)])),
              patch.object(market,"open_tdx_client",return_value=Mock()),
              patch.object(market,"download_concepts",side_effect=[frame,ValueError()])):
            p=Path(tmp)
            self.assertIs(close_inputs.read_concepts(None,p,None,dt.date(2026,12,8))[0],frame)
            self.assertIsNone(close_inputs.read_concepts(None,p,None,dt.date(2026,12,9))[0])
            prior,day=close_inputs.prior_concepts(p,dt.date(2026,12,9))
            self.assertEqual(day,"2026-12-08")
            self.assertEqual(prior.to_dict("records"),frame.to_dict("records"))
