"""Synthetic-only independent final observation gate after durable ISSUED.

No live capture or OS sink. Injected provider must be separate and genuine;
this candidate supports only synthetic calibrated profile evidence. No retries.
"""
from dataclasses import dataclass,asdict
from copy import deepcopy
import hashlib,json,math,threading,re
import cv2,numpy as np
from game_hud_diagnostic import Window,validate_window
from dedicated_route_fence import Scope,scope_ok
from route_registry_candidate import Owner,require
from trade_task_runtime import ScreenshotFixture,SubmissionPermit,Ledger,fixture_check
from trade_task_orchestrator import Phase,Evidence

TTL=.25
ROLES={'station','side','commodity','quantity','unit_price','total','confirmation','balance','cargo'}
def finite(x):return type(x) in (float,int) and math.isfinite(x)
def digest(v):return hashlib.sha256(json.dumps(asdict(v),sort_keys=True,separators=(',',':'),allow_nan=False).encode()).hexdigest()
def rect_ok(rect,w,h):
    return type(rect) is tuple and len(rect)==4 and all(type(x) is int for x in rect) and 0<=rect[0]<rect[2]<=w and 0<=rect[1]<rect[3]<=h

@dataclass(frozen=True)
class SyntheticProfile:
    profile_id:str
    width:int
    height:int
    body:tuple
    roles:tuple # (name, rect), every required role inside exact body
    def validate(self):
        require(type(self.profile_id) is str and self.profile_id.startswith('synthetic:') and
                type(self.width) is int and type(self.height) is int and 100<=self.width<=8192
                and 100<=self.height<=8192 and self.width*self.height<=16_777_216
                and rect_ok(self.body,self.width,self.height) and type(self.roles) is tuple
                and len(self.roles)==len(ROLES),'explicit synthetic profile only')
        require(all(type(v) is tuple and len(v)==2 and type(v[0]) is str and
                    rect_ok(v[1],self.width,self.height) for v in self.roles)
                and {v[0] for v in self.roles}==ROLES,'incomplete relevant-body role coverage')
        l,t,r,b=self.body
        require(all(l<=x[0]<=x[2]<=r and t<=x[1]<=x[3]<=b for _,x in self.roles),
                'role outside calibrated body')

@dataclass(frozen=True)
class FinalCapture:
    capture_id:str
    fixture:ScreenshotFixture
    scope:Scope
    before:Window
    after:Window
    profile_id:str
    mono_started:float
    mono_finished:float
    wall_started:float
    wall_finished:float

def body_image(f,profile):
    require(type(f) is ScreenshotFixture and (f.width,f.height)==(profile.width,profile.height)
            and type(f.png_bytes) is bytes and 33<=len(f.png_bytes)<=20*1024*1024,
            'fixture/profile geometry mismatch')
    img=cv2.imdecode(np.frombuffer(f.png_bytes,dtype=np.uint8),cv2.IMREAD_UNCHANGED)
    require(isinstance(img,np.ndarray) and img.dtype==np.uint8 and img.shape[:2]==(profile.height,profile.width)
            and img.ndim==3 and img.shape[2] in (3,4) and int(img.max())-int(img.min())>=2,
            'invalid or blank fixture pixels')
    l,t,r,b=profile.body
    return img[t:b,l:r]

class FinalObservationGate:
    """One current issued ledger and one fresh observation. No authority
    from pixels alone. Dedicated coordinator still verifies actual owner."""
    def __init__(self,*,owner,scope,profile,capture_provider,mono,wall,revoked):
        require(type(owner) is Owner and scope_ok(scope) and type(profile) is SyntheticProfile
                and all(callable(x) for x in (capture_provider,mono,wall,revoked)),
                'explicit owner/profile/capture/clock/stop required')
        profile.validate()
        self.owner=owner;self.scope=scope;self.profile=profile;self.capture_provider=capture_provider
        self.mono=mono;self.wall=wall;self.revoked=revoked
        self.issued=None;self.issue_mono=None;self.issue_wall=None;self.last=None
        self.attempted=False;self.capture=None;self.context_digest=None;self.consumed=False;self.thread=None
        self.original_digest=None
    def _time(self):
        a=self.mono();w=self.wall();b=self.mono()
        require(all(finite(v) for v in (a,w,b)) and 0<=b-a<=.01,'independent clock bracket invalid')
        if self.last is not None:
            la,lw,lb=self.last
            require(a>=lb and w>=lw and la<=a and
                    abs((w-lw)-(a-la))<=.05,'wall/monotonic clock discontinuity')
        require(self.revoked() is False,'manual takeover or monitor unavailable')
        # Include the stop/monitor-read duration too, not only the sample
        # taken before it. This matters at the last fake dispatch boundary.
        c,v,d=self.mono(),self.wall(),self.mono()
        require(all(finite(x) for x in (c,v,d)) and c>=b and 0<=d-c<=.01
                and v>=w and abs((v-w)-(c-a))<=.05,'final monitor clock bracket invalid')
        self.last=(c,v,d)
        if self.issue_mono is not None:
            require(threading.get_ident()==self.thread and 0<=d-self.issue_mono<=TTL,
                    'post-ISSUED hard final observation deadline exceeded')
        return a,w,d
    def note_issued(self,l):
        require(self.issued is None and type(l) is Ledger and l.task.phase==Phase.ISSUED
                and l.consumed_tokens==(l.task.token,),'actual one durable issuance required')
        a,w,b=self._time()
        self.issued=deepcopy(l);self.issue_mono=a;self.issue_wall=w;self.thread=threading.get_ident()
    def observe(self,original,old_preview):
        require(self.issued is not None and not self.attempted and not self.consumed
                and old_preview.frame_id==original.digest and old_preview.captured_at==original.captured_at,
                'original verified claim fixture not exact or observation reused')
        self.attempted=True
        a,w,b=self._time()
        original_pixels=body_image(original,self.profile)
        _,request_wall,request_mono=self._time()
        c=self.capture_provider()  # new independent acquisition; no expected labels/old frame passed
        end,wall_end,end_hi=self._time()
        require(type(c) is FinalCapture and type(c.capture_id) is str and
                re.fullmatch(r'[0-9a-f]{32}',c.capture_id) is not None
                and c.scope==self.scope and c.profile_id==self.profile.profile_id
                and type(c.before) is Window and type(c.after) is Window and c.before==c.after
                and (c.before.hwnd,c.before.pid)==(self.scope.hwnd,self.scope.pid),
                'new independent capture scope/profile/window unavailable')
        box=validate_window(c.before);validate_window(c.after)
        require((box['width'],box['height'])==(self.profile.width,self.profile.height)
                and all(finite(x) for x in (c.mono_started,c.mono_finished,c.wall_started,c.wall_finished))
                and self.issue_mono<c.mono_started and request_mono<=c.mono_started<=c.mono_finished<=end
                and self.issue_wall<c.wall_started and request_wall<=c.wall_started<=c.wall_finished<=wall_end
                and abs((c.wall_started-self.issue_wall)-(c.mono_started-self.issue_mono))<=.05,
                'new capture timestamp outside post-issuance bracket')
        f=c.fixture
        require(type(f) is ScreenshotFixture and f is not original and f.digest!=original.digest
                and f.window_id==self.scope.hwnd and f.captured_at==c.wall_started
                and f.captured_at>original.captured_at,'old/replayed fixture or unproven new pixels')
        fixture_check(f,wall_end,self.issued.task.preview_age)
        require(np.array_equal(original_pixels,body_image(f,self.profile)),
                'new relevant dialog body changed; reject without retry')
        self.original_digest=original.digest;self.capture=c
        self._time()
        return f
    def bind_context(self,e,wall):
        require(self.capture is not None and self.context_digest is None and type(e) is Evidence
                and e.preview.frame_id==self.capture.fixture.digest
                and e.preview.captured_at==self.capture.fixture.captured_at
                and e.cursor==self.issued.task.baseline and e.context==self.issued.task.context
                and e.context.ship_id==self.scope.ship_id and finite(wall)
                and self.capture.wall_finished<=wall<=self.issued.task.deadline,
                'independent new context is not exact issued baseline')
        self.context_digest=digest(e)
        self._time()
    def check(self,bridge,permit,scope,owner):
        self._time()
        require(self.capture is not None and self.context_digest is not None and not self.consumed
                and scope==self.scope and owner==self.owner and bridge.owner==owner
                and bridge.final_observation is self and bridge.ledger==self.issued
                and type(permit) is SubmissionPermit and permit.token==self.issued.task.token
                and (permit.order_id,permit.side,permit.commodity,permit.market,permit.amount,permit.unit_price,permit.total)==
                    (self.issued.task.order.order_id,self.issued.task.order.side,self.issued.task.order.commodity,
                     self.issued.task.order.market,self.issued.task.order.amount,self.issued.task.unit_price,
                     self.issued.task.order.amount*self.issued.task.unit_price) and bridge.pre is not None
                and bridge.pre.preview.frame_id==self.capture.fixture.digest
                and digest(bridge.pre)==self.context_digest,
                'final observation/owner/issued permit changed, missing or consumed')
        self._time()
    def consume(self,bridge,permit,scope,owner):
        self.check(bridge,permit,scope,owner)
        self.consumed=True
        return True
