"""Read-only Gold/Silver Type-9 market visual diagnostic; no execution authority.

Caller independently supplies exact profile, reviewed blank label-tail raster,
and relevant current market/account/cargo facts. No capture, registry or input.
Only BUY quantity/confirmation and SELL confirmation are calibrated. Unknown
commodity, label/background change, or incomplete independent reading refuses.
"""
from dataclasses import dataclass
import math,re,hashlib
import numpy as np
from trade_dialog_recognition import Text,crop,norm,credits,fraction,unit_credits,orange_ratio,BUY_FILL,QTY_FILL
from type9_buy_fixture_recognition import ROIS as BUY_ROIS,total_credits
from type9_sale_fixture_recognition import ROIS as SELL_ROIS,profit_value
from trade_type6_fixture_recognition import SELL_FILL,SELL_QTY
from zero_total_visual import read_displayed_zero,valid_calibration

NATIVE=(1600,2560,3)
HEX=re.compile(r'[a-f0-9]{64}')
# Only exact independently archived market IDs with both real side fixtures.
# No auto-discovery from OCR strings or prefix matches.
COMMODITIES={128049154:('gold','\u0417\u043e\u043b\u043e\u0442\u043e'),128049155:('silver','\u0421\u0435\u0440\u0435\u0431\u0440\u043e')}
# Only actually observed focus/side combinations. Silver quantity is limited
# below to zero/one and its separate reviewed calibration.
SUPPORTED={('buy','quantity'):frozenset(COMMODITIES),
           ('buy','confirmation'):frozenset(COMMODITIES),('sell','confirmation'):frozenset(COMMODITIES)}
LABELS={'buy':('\u041a\u0443\u043f\u0438\u0442\u044c \u0442\u043e\u0432\u0430\u0440','\u041a\u0443\u043f\u0438\u0442\u044c'),
        'sell':('\u041f\u0440\u043e\u0434\u0430\u0442\u044c \u0442\u043e\u0432\u0430\u0440','\u041f\u0440\u043e\u0434\u0430\u0442\u044c')}
TAIL={'buy':(1000,495,1395,545),'sell':(940,480,1395,535)}
QUANTITY_TOTAL=(870,705,1165,760)
SILVER_QUANTITY_TOTAL=(862,704,1159,770)
TOTAL_ROW=(662,704,1395,770)

@dataclass(frozen=True)
class Calibration:
    profile:str
    side:str
    empty_item_tail_sha256:str # independently reviewed full remainder of title line
    silver_quantity_hover_tail_sha256:str|None=None
    silver_quantity_empty_total_exterior_sha256:str|None=None

@dataclass(frozen=True)
class Facts:
    station:str
    commodity_id:int
    commodity:str
    side:str
    unit_price:int
    balance:int
    cargo_count:int
    capacity:int
    stock_or_demand:int
    owned:int
    expected_quantity:int

@dataclass(frozen=True)
class Result:
    observed:bool
    reason:str
    values:dict|None=None
    diagnostic_only:bool=True
    action_authorized:bool=False
    navigation_permit:bool=False
    submission_permit:bool=False

class Unknown(Exception):pass
def need(condition,reason):
    if not condition:raise Unknown(reason)

def sha(pixels):return hashlib.sha256(np.ascontiguousarray(pixels).tobytes()).hexdigest()

def silver_total_exterior(img):
    # Entire reviewed total line outside the fixed OCR crop, including both
    # blank margins. Not a mask/tolerance; any changed pixel refuses.
    l,t,r,b=TOTAL_ROW;x,_,z,_=SILVER_QUANTITY_TOTAL
    return np.concatenate((img[t:b,l:x],img[t:b,z:r]),axis=1)

def exact(reader,img,roi,role,threshold=.90):
    t=reader(crop(img,roi))
    need(type(t) is Text and type(t.text) is str and type(t.confidence) in (float,int)
         and math.isfinite(t.confidence) and threshold<=t.confidence<=1,'invalid_or_low_ocr:'+role)
    return t.text

def inspect(img,reader,facts,*,profile,calibration,mode,zero_cal=None):
    try:
        need(isinstance(img,np.ndarray) and img.shape==NATIVE and img.dtype==np.uint8,'native_shape')
        need(type(calibration) is Calibration and type(profile) is str and HEX.fullmatch(profile)
             and profile==calibration.profile and type(calibration.empty_item_tail_sha256) is str
             and HEX.fullmatch(calibration.empty_item_tail_sha256),'exact_profile_or_calibration')
        need(type(facts) is Facts and facts.side in ('buy','sell') and calibration.side==facts.side
             and (facts.side,mode) in (('buy','quantity'),('buy','confirmation'),('sell','confirmation')),'unsupported_side_mode')
        need(type(facts.commodity_id) is int and facts.commodity_id in COMMODITIES,'unsupported_commodity_id')
        need(facts.commodity_id in SUPPORTED[(facts.side,mode)],'unreviewed_commodity_side_focus')
        name,label=COMMODITIES[facts.commodity_id]
        need(facts.commodity==name and isinstance(facts.station,str) and bool(facts.station.strip()),'independent_identity')
        need(all(type(v) is int for v in (facts.unit_price,facts.balance,facts.cargo_count,facts.capacity,facts.stock_or_demand,facts.owned,facts.expected_quantity))
             and facts.capacity==784 and 0<=facts.owned<=facts.cargo_count<=facts.capacity
             and facts.unit_price>0 and facts.balance>=0 and facts.stock_or_demand>=0 and facts.expected_quantity>0,'independent_numeric_facts')
        side=facts.side
        silver_quantity=side=='buy' and mode=='quantity' and name=='silver'
        if silver_quantity:
            need(all(type(h) is str and HEX.fullmatch(h) for h in
                     (calibration.silver_quantity_hover_tail_sha256,calibration.silver_quantity_empty_total_exterior_sha256))
                 and calibration.silver_quantity_hover_tail_sha256!=calibration.empty_item_tail_sha256,
                 'silver_quantity_calibration_unreviewed')
        rois=BUY_ROIS if side=='buy' else SELL_ROIS
        action_fill,qty_fill=(BUY_FILL,QTY_FILL) if side=='buy' else (SELL_FILL,SELL_QTY)
        a,q=orange_ratio(img,action_fill),orange_ratio(img,qty_fill)
        if mode=='quantity':need(q>=.80 and a<=.05,'quantity_focus_not_verified')
        else:need(a>=.90 and q<=.15,'confirmation_focus_not_verified')
        # Old narrow OCR is trustworthy on these two short labels only. Its
        # entire trailing text-line remainder must be the exact reviewed empty
        # raster, preventing a longer commodity prefix from passing.
        tail=sha(crop(img,TAIL[side]));hover=silver_quantity and tail==calibration.silver_quantity_hover_tail_sha256
        need(tail==calibration.empty_item_tail_sha256 or hover,'item_tail_not_exact_empty')
        get=lambda role,roi=None:exact(reader,img,rois[role] if roi is None else roi,role,.85 if side=='buy' and role=='heading' else .90)
        station,heading,item=get('station'),get('heading'),get('item')
        need(norm(station)==norm(facts.station) and norm(heading)==norm(LABELS[side][0]) and norm(item)==norm(label),'exact_station_side_item_mismatch')
        qty=fraction(get('qty'));unit=unit_credits(get('unit'));balance=credits(get('balance'));cargo=fraction(get('cargo'))
        if side=='buy':maximum=min(facts.stock_or_demand,facts.capacity-facts.cargo_count,facts.balance//facts.unit_price)
        else:
            # Full-lot only, actual recorded demand was above owned quantity.
            # Do not assume how UI caps partial demand or loss-selling works.
            need(facts.stock_or_demand>=facts.owned and facts.expected_quantity==facts.owned,'unsupported_sell_lot')
            maximum=facts.owned
        need(0<facts.expected_quantity<=maximum and qty is not None and qty[1]==maximum
             and 0<=qty[0]<=facts.expected_quantity and unit==facts.unit_price and balance==facts.balance
             and cargo==(facts.cargo_count,facts.capacity),'exact_qty_cap_unit_balance_cargo_mismatch')
        if mode=='confirmation':need(qty[0]==facts.expected_quantity,'unexpected_final_quantity')
        if silver_quantity:
            # One current non-submitting visit observed only 0 and 1 units.
            # Exact hover raster is positively calibrated for 1, never 0.
            need((qty[0]==0 and not hover) or (qty[0]==1 and hover),'silver_quantity_outside_reviewed_observations')
            need(sha(silver_total_exterior(img))==calibration.silver_quantity_empty_total_exterior_sha256,
                 'silver_total_exterior_not_exact_empty')
        if qty[0]==0:
            need(side=='buy' and mode=='quantity' and valid_calibration(zero_cal) and zero_cal.profile_id==profile,'explicit_buy_zero_only')
            z=read_displayed_zero(img,zero_cal,profile_id=profile,dialog_context_verified=True,field_role='buy_total')
            need(z.exact_visual_zero is True and z.displayed_total==0 and z.diagnostic_only and not z.submission_permit and not z.action_authorized,'explicit_zero_unverified')
            total=0;method='exact_zero_raster'
        else:
            txt=get('total',SILVER_QUANTITY_TOTAL if silver_quantity else QUANTITY_TOTAL if mode=='quantity' else None)
            total=total_credits(txt) if side=='buy' else credits(txt);method='fixed_ocr'
        need(total is not None and total==qty[0]*unit,'total_arithmetic_mismatch')
        if side=='buy':need(total<=balance and qty[0]+cargo[0]<=cargo[1],'buy_bounds_mismatch')
        profit=None
        if side=='sell':
            profit=profit_value(get('profit'))
            need(profit is not None and 0<=profit<=total,'unverified_displayed_nonnegative_profit')
        # Quantity mode can have a disabled/dim button. Never infer enabled
        # status from visibility. Confirmation requires exact button text.
        if mode=='confirmation':need(norm(get(side))==norm(LABELS[side][1]),'exact_action_button_label')
        return Result(True,'visual_fields_observed',dict(station=station,commodity_id=facts.commodity_id,commodity=name,side=side,
             mode=mode,quantity=qty,unit_price=unit,total=total,balance=balance,cargo=cargo,profit=profit,total_method=method))
    except Unknown as exc:return Result(False,str(exc))
    except Exception:return Result(False,'visual_reader_or_context_unavailable')
