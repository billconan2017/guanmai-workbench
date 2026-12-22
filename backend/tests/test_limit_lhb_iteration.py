import importlib.util
from pathlib import Path
spec=importlib.util.spec_from_file_location('limit_lhb_iteration',Path(__file__).resolve().parents[2]/'scripts/iterate_limit_lhb.py')
m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)

def test_duplicate_lhb_reasons_never_multiply_money():
 assert m.positive_net([100,100])==100
 assert m.positive_net([100,200]) is None
 assert m.positive_net([100,None]) is None
 assert m.positive_net([100,float('nan')]) is None
 assert m.positive_net([-100]) is None
 assert m.positive_net([]) is None

def test_malformed_legacy_codes_are_rejected():
 assert m.normalize('000001.SZ')=='000001'
 assert m.normalize('bad-code') is None
 assert m.normalize('000001junk') is None
