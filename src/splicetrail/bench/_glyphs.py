"""Letters and digits as pixels, so the text test pages need no installed font.

DejaVu Sans at 14 px, one row of glyphs side by side (ink 0-255), compressed.
A font found on the machine would make the pages differ from one to the next.
"""

import base64
import zlib
from typing import Dict

import numpy as np

CHARS = "abcdefghijklmnopqrstuvwxyz0123456789"
HEIGHT = 17
_WIDTHS = (
    9,
    9,
    8,
    9,
    9,
    5,
    9,
    9,
    4,
    4,
    8,
    4,
    14,
    9,
    9,
    9,
    9,
    6,
    7,
    5,
    9,
    8,
    11,
    8,
    8,
    7,
    9,
    9,
    9,
    9,
    9,
    9,
    9,
    9,
    9,
    9,
)
_SHEET = (
    b"c-rll2~d+q6o6kqB^L-<ud!OO_2RG~f_6Mm#*SK1sUx&lwBA-"
    b"l>p`j3`+y>f29Kf=1}gQy1CfFi&5T%W#}jo5jv@-"
    b"gAVTB_Nk~Exwr~GGC#BA4r`4IdGui+BZ+HK<`|W#gcLMOXye<Dmk;Jv8{Yh-"
    b"|;vlXitqjQ8%l^y?D*vxJh17P3|AteJ=oJUfDApBD#HV0h0g0fBK^f0#&iSIyEwM~h@CDmzDLIMtT7sp"
    b"XzIQ+LT%ITZxKA}C6M(l%s(rl05x^x;s<}GsB{@aidf|XKfYUhr47U|}KY&QFAIm8xv`eRCy1$#}ba$R"
    b"-97}aR<<}TaS52cjl%44%SQx^-^d-"
    b"{(5@mkeQHoUnnfJVfi&gIf>?foqw+~&VIHS5|n*#u6d9mjDZ~$&{L&d=?<iuG~qP;g4;3Tpx0e-"
    b"5IRZEi7pUHPS+WS**!*o_YbgHUuM~^I3MI_jCZMVHrcO%Hwn#GDle5~OjjJ>6P810xww-xS0VaH=)SWw"
    b"jlg(GLiE89RHk^~TQp;P60fPvbnv#Z-"
    b";Q%2@+#u4&Cg1!JZ(wPOboM>^<&ooKW4Oj{9f0ARzDZY|tMZK+t3vijbNA3yW8>t80V0W#{fg+rUghaa"
    b"r%2xnvkxzE<$Jy*E@$D!gIADEI06(z$bAVMhvG-n7Cs4J-IMX>mG24#Q^oC%QY={s}Xs-H9IMq17rfa-"
    b"(sM|)ZyNxxA6-"
    b"n~~AqX2I`MqL&Sbs8ea?_2&KvIVa^+REv{64^MYhY~CN4%m`5Hw6dchCmYW%Q|A$5AasA?{HNPF<TnWu"
    b"AgBRp@H)<6dAnX_WF@Zxo7uuwrUcNlh<);_EcBW(o+Jr%_HfO}q^Qah}&{WXXWvxPVdeG+{VOCI+r*48"
    b"E?vz;fd2LIE75bYXPw4yW33T2?pG6nBzSC=?#Xs%(z6D_1)mh1(*lHH#IH<e{cF>1mBSGbhMG2Z>N{;o"
    b"53Ayg}2A--HQ6^f<Ld2yh?=V98VTRB*X>n&U#kQCgvH!6~DhkF^&e8tNSp_joL)x#4c^M-"
    b")8(^jptr$`b@k-"
    b"^s+2K6Vmf{FeGup_kw*V+DX`c6Bo$xFHe>HITRrA_JHKo}@R{Ka0Va7!1Z{@`&Zcs<Y|Bwo&iOvf=bZ>"
    b"ub(WOyiYJrq!CedXT;-B%QZfvseMiP82w2D-"
    b"wcvEjdk9^5K^h42e9D1zZaMSdGEvbl*4xoBa*l;5N;R4%vSQf#tMPWzQ)_>CXzT^P47t`*WNm!-"
    b"<x56`KJJx-fyil+DE1zcayCK7=1sgU<O*N@Zi_J}Gd@liq9V(1bZmvX7m)AL(!6<j$_Zk9e3qN;!F%)o"
    b"j|f<8-<*(ZY!~UfF2oWa{e4aN3_|wdQI6Ip73ty<6d7!|6CSaqGi7>qi5OS9vHLHyw;Y*M@#-"
    b"17!ktR{1a=jeU+EYBlaQDu-L5D(ftS5VrJUH5ZQp$g-&yGACa*{VWQ-"
    b"@oTKVFEx$I%!hZ$2Y7ap5OX9{VBF1T<4$Xe2!7*A8%{QH_ZLoa1D=Uq$cd|^b1x8Cty!$t9G^FK!0Fv|"
    b"2{ANC={Be2EO~-CU#L&Zh0zZ&Jwe->N0-"
    b"&p7>#_e=Q2LRnu3@k_cT`5?eh2r<p^u`$;~yLr&fPTz__HGR@O30RM7C_C>h=*Y@d#*Wze=ZR^WY`;Y6"
    b"a_2g-"
    b"3#G1U{D2V))=mH2jGGVDf0xXXJB*P8Qqu}_EXq;*cffckq*5MLJHy3UlxS!)(6OrN0#KIHmTE(Fo9n0q"
    b"#t_HX|kZGs?u5sh59W{5)8224+JQdiEoOUTYuqeBnyQb$_u1<UEZz`|*b8Pkd3&YhPVLv1*n80qYOMBN"
    b"XAR};qfmr@Uh;v}X$y?h97bWJ?KoN(uU7Ym#K#uVwwma8bIl;hR4+c6_@zImj%imu8_Q9ezkCpIi9(v|"
    b"M%Y~sXEL-"
    b"o0Rt#bm8s$DPQ)NaQ!)4jlK&0>Y=<2e6LW9cRbaKEA^AWW~5?V*_v9G(z*E<qd_43LlMDNsKOkFo02^o"
    b"FNI514DZ7r=~%y244Q9m6Patd<dQA|vwZ<@v#2!)aJv{nIQj`a0pRwlo&612B>dV%nW|m1#=0AfAqC^;"
    b"Jo3uX+vSJcw$c$&LRfw|~3a>`RvOVt6A<(4tOV6B>KkD?7_(y(UgUM(;P16E9I#mmknVsXD=ZJ)C5U=("
    b"m4iyg}tpZ7O?1"
)


def load_glyphs() -> Dict[str, np.ndarray]:
    """Character -> ink (uint8, HEIGHT x advance width)."""
    raw = zlib.decompress(base64.b85decode(_SHEET))
    sheet = np.frombuffer(raw, dtype=np.uint8).reshape(HEIGHT, sum(_WIDTHS))
    glyphs, x = {}, 0
    for char, width in zip(CHARS, _WIDTHS):
        glyphs[char] = sheet[:, x : x + width]
        x += width
    return glyphs
