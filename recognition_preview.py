"""Local recognition test. Does not read the live game or generate inputs."""
import os
import pathlib
import sys
import time
from types import SimpleNamespace
import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

ROOT = pathlib.Path(__file__).resolve().parent
os.chdir(ROOT)

def test_ocr(language):
    from OCR import OCR
    labels = ["\u0421\u0412\u0415\u0420\u0425\u041f\u0420\u041e\u0412\u041e\u0414\u041d\u0418\u041a\u0418",
              "\u0421\u0415\u0420\u0415\u0411\u0420\u041e", "Havilland's Inheritance", "5 648"]
    if language == "en":
        labels = ["SUPERCONDUCTORS", "SILVER", "Havilland's Inheritance", "5 648"]
    img = Image.new("RGB",(900,360),(21,19,17))
    d = ImageDraw.Draw(img)
    font = ImageFont.truetype("C:/Windows/Fonts/arial.ttf",46)
    for i,text in enumerate(labels):
        d.text((24,16+i*85), text, font=font, fill=(239,145,35))
    ap = SimpleNamespace(config={"OCRLanguage":language,"OCRMobile":True},debug_ocr=False)
    start=time.monotonic()
    recognizer=OCR(ap,None)
    frame=cv2.cvtColor(np.array(img),cv2.COLOR_RGB2BGRA)
    result=recognizer.image_simple_ocr(frame)
    if result is None: raise RuntimeError("OCR returned no result")
    normalized=[x.casefold().replace(" ","") for x in result]
    expected=[x.casefold().replace(" ","") for x in labels]
    count=sum(x in normalized for x in expected)
    print("OCR", language, f"{count}/{len(labels)}", "result:", result,
          "elapsed", round(time.monotonic()-start,2), flush=True)
    assert count==len(labels), "Synthetic labels not all recognized"

def test_yolo():
    pairs=[("compass-model","navpoint"),("target-model","target")]
    for model,fixture in pairs:
        model_path=ROOT/"Yolo26"/model/"weights/best.onnx"
        image_path=next((ROOT/"test"/fixture).glob("*.png"))
        frame=cv2.imread(str(image_path))
        assert frame is not None
        import onnxruntime as ort
        options=ort.SessionOptions()
        options.intra_op_num_threads=2
        options.inter_op_num_threads=1
        net=ort.InferenceSession(str(model_path), options, providers=["CPUExecutionProvider"])
        h,w=frame.shape[:2]
        ratio=min(640/h,640/w)
        resized=cv2.resize(frame,(round(w*ratio),round(h*ratio)))
        pad=np.full((640,640,3),114,dtype=np.uint8)
        y,x=(640-resized.shape[0])//2,(640-resized.shape[1])//2
        pad[y:y+resized.shape[0],x:x+resized.shape[1]]=resized
        tensor=cv2.dnn.blobFromImage(pad,1/255,(640,640),swapRB=True)
        start=time.monotonic()
        result=net.run(None,{net.get_inputs()[0].name:tensor})[0]
        assert np.isfinite(result).all() and result.size>0
        print("ONNX",model,"shape",result.shape,"inference seconds",
              round(time.monotonic()-start,3), "maximum score", float(np.max(result[...,4])), flush=True)

if __name__=="__main__":
    if len(sys.argv)>1 and sys.argv[1]=="yolo":
        test_yolo()
    else:
        test_ocr(sys.argv[1] if len(sys.argv)>1 else "ru")
