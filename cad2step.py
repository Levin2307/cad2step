#!/usr/bin/env python
"""
cad2step.py - Konvertiert 3D-Volumenkörper aus DXF / DWG / SAT / SAB nach STEP.

Warum normale Exporte "leer" sind:
    3D-Körper (3DSOLID, BODY, REGION, SURFACE) werden in DXF/DWG nicht als
    Linien/Flächen gespeichert, sondern als eingebettete ACIS-Modellerdaten
    (ab DXF R2013 sogar binär als "SAB" im Abschnitt ACDSDATA).
    FreeCAD, ezdxf usw. ignorieren diese Daten -> leere STEP-Datei.

Dieses Programm
    1. liest die ACIS-Daten aller Volumenkörper (auch in Blöcken/INSERTs),
    2. baut daraus mit OpenCascade echte B-Rep-Volumenkörper
       (Ebene, Zylinder, Kegel, Kugel, Torus, Linien, Kreise/Ellipsen,
       B-Splines nach bestem Bemühen),
    3. schreibt eine STEP-Datei (AP214, ein Teil pro Körper, benannt nach Layer).

Aufruf:
    python cad2step.py zeichnung.dxf                -> zeichnung.step
    python cad2step.py zeichnung.dwg -o teil.step   (DWG braucht ODA File Converter)
    python cad2step.py export.sat                   (SAT aus ZWCAD-Befehl ACISOUT)

Benötigt:  pip install ezdxf cadquery-ocp
"""
from __future__ import annotations

import argparse
import math
import os
import sys
import tempfile
from dataclasses import dataclass, field

import ezdxf
from ezdxf.acis import sab, sat
from ezdxf.acis.const import Tags
from ezdxf.math import Matrix44

from OCP.BRep import BRep_Builder, BRep_Tool
from OCP.BRepBuilderAPI import (
    BRepBuilderAPI_MakeEdge,
    BRepBuilderAPI_MakeFace,
    BRepBuilderAPI_MakeSolid,
    BRepBuilderAPI_Sewing,
    BRepBuilderAPI_Transform,
)
from OCP.BRepCheck import BRepCheck_Analyzer
from OCP.BRepGProp import BRepGProp
from OCP.BRepLib import BRepLib
from OCP.BRepOffsetAPI import BRepOffsetAPI_MakeFilling
from OCP.GeomAbs import GeomAbs_C0
from OCP.Geom import (
    Geom_BSplineCurve,
    Geom_BSplineSurface,
    Geom_Circle,
    Geom_ConicalSurface,
    Geom_CylindricalSurface,
    Geom_Ellipse,
    Geom_Line,
    Geom_Plane,
    Geom_SphericalSurface,
    Geom_SurfaceOfLinearExtrusion,
    Geom_ToroidalSurface,
)
from OCP.GeomAPI import GeomAPI_ProjectPointOnCurve, GeomAPI_ProjectPointOnSurf
from OCP.GProp import GProp_GProps
from OCP.IFSelect import IFSelect_RetDone
from OCP.Interface import Interface_Static
from OCP.ShapeFix import ShapeFix_Shape, ShapeFix_Shell, ShapeFix_Solid
from OCP.STEPCAFControl import STEPCAFControl_Writer
from OCP.STEPControl import STEPControl_AsIs
from OCP.TColgp import TColgp_Array1OfPnt, TColgp_Array2OfPnt
from OCP.TColStd import (
    TColStd_Array1OfInteger,
    TColStd_Array1OfReal,
    TColStd_Array2OfReal,
)
from OCP.TCollection import TCollection_ExtendedString
from OCP.TDataStd import TDataStd_Name
from OCP.TDocStd import TDocStd_Document
from OCP.TopAbs import TopAbs_FACE, TopAbs_SHELL, TopAbs_SOLID
from OCP.TopExp import TopExp_Explorer
from OCP.TopoDS import TopoDS, TopoDS_Compound, TopoDS_Face, TopoDS_Shell, TopoDS_Wire
from OCP.XCAFDoc import XCAFDoc_DocumentTool
from OCP.gp import gp_Ax2, gp_Ax3, gp_Dir, gp_GTrsf, gp_Pnt, gp_Trsf, gp_Vec, gp_Mat

SOLID_TYPES = ("3DSOLID", "BODY", "REGION", "SURFACE", "PLANESURFACE",
               "EXTRUDEDSURFACE", "LOFTEDSURFACE", "REVOLVEDSURFACE",
               "SWEPTSURFACE")
TOL = 1e-6
FIT_TOL = 0.5   # mm: max. Abstand Randkante <-> Fläche (genäherte ACIS-Kurven)


def log(msg: str) -> None:
    print(msg, flush=True)


# --------------------------------------------------------------------------
#  Einheitlicher Token-Leser für SAT (Text) und SAB (binär)
# --------------------------------------------------------------------------
class Tok:
    __slots__ = ("kind", "value")

    def __init__(self, kind, value):
        self.kind = kind      # num, str, bool, ptr, vec, open, close
        self.value = value

    def __repr__(self):
        return f"{self.kind}:{self.value}"


def _is_ptr(v) -> bool:
    return hasattr(v, "is_null_ptr") and hasattr(v, "data")


def normalize(record, binary: bool) -> list[Tok]:
    out: list[Tok] = []
    if binary:
        for t in record.data:
            tag, v = t.tag, t.value
            if tag in (Tags.INT, Tags.DOUBLE, Tags.FLOAT, Tags.SHORT,
                       Tags.BYTE, Tags.CHAR):
                out.append(Tok("num", float(v)))
            elif tag in (Tags.LOCATION_VEC, Tags.DIRECTION_VEC):
                out.append(Tok("vec", tuple(v)))
            elif tag == Tags.BOOL_TRUE:
                out.append(Tok("bool", True))
            elif tag == Tags.BOOL_FALSE:
                out.append(Tok("bool", False))
            elif tag == Tags.POINTER:
                out.append(Tok("ptr", v))
            elif tag == Tags.SUBTYPE_START:
                out.append(Tok("open", "{"))
            elif tag == Tags.SUBTYPE_END:
                out.append(Tok("close", "}"))
            elif tag == Tags.ENUM:
                out.append(Tok("str", f"enum{v}"))
            else:
                out.append(Tok("str", str(v)))
    else:
        for v in record.data:
            if _is_ptr(v):
                out.append(Tok("ptr", v))
                continue
            s = str(v)
            if s == "{":
                out.append(Tok("open", s))
            elif s == "}":
                out.append(Tok("close", s))
            elif s.startswith("@"):
                continue  # Längenpräfix eines Strings, Wert folgt
            else:
                try:
                    out.append(Tok("num", float(s)))
                except ValueError:
                    out.append(Tok("str", s))
    return out


# SAT-Schlüsselwörter, die im binären Format als BOOL_TRUE kodiert sind
SAT_TRUE_WORDS = {"reversed", "reverse_v", "reversed_v", "F", "double", "in",
                  "rotate", "reflect", "shear"}
SAT_BOOL_WORDS = SAT_TRUE_WORDS | {"forward", "forward_v", "I", "single",
                                   "out", "no_rotate", "no_reflect", "no_shear"}


class Reader:
    def __init__(self, toks: list[Tok]):
        self.t = toks
        self.i = 0
        self._pending: list[float] = []

    def peek(self):
        return self.t[self.i] if self.i < len(self.t) else None

    def ptr(self):
        tk = self.t[self.i]
        if tk.kind != "ptr":
            raise ValueError(f"Pointer erwartet, gefunden {tk}")
        self.i += 1
        return None if tk.value.is_null_ptr else tk.value

    def num(self) -> float:
        if self._pending:
            return self._pending.pop(0)
        tk = self.t[self.i]
        self.i += 1
        if tk.kind == "num":
            return tk.value
        if tk.kind == "vec":
            self._pending = list(tk.value[1:])
            return tk.value[0]
        raise ValueError(f"Zahl erwartet, gefunden {tk}")

    def vec(self):
        tk = self.t[self.i]
        if tk.kind == "vec":
            self.i += 1
            return tk.value
        return (self.num(), self.num(), self.num())

    def bool(self) -> bool:
        tk = self.t[self.i]
        self.i += 1
        if tk.kind == "bool":
            return tk.value
        if tk.kind == "str" and tk.value in SAT_BOOL_WORDS:
            return tk.value in SAT_TRUE_WORDS
        raise ValueError(f"Bool erwartet, gefunden {tk}")

    def interval(self):
        tk = self.peek()
        if tk is not None and tk.kind == "str" and tk.value == "I":
            self.i += 1
            return None
        if tk is not None and tk.kind == "str" and tk.value == "F":
            self.i += 1
            return self.num()
        if tk is not None and tk.kind == "bool":
            self.i += 1
            return self.num() if tk.value else None
        return self.num()


# --------------------------------------------------------------------------
#  ACIS-Modell lesen (nur was wir brauchen)
# --------------------------------------------------------------------------
@dataclass
class AcisModel:
    records: list
    binary: bool
    units_mm: float = 1.0
    toks: dict = field(default_factory=dict)

    _subtypes: list | None = None

    def reader(self, rec) -> Reader:
        key = id(rec)
        if key not in self.toks:
            self.toks[key] = normalize(rec, self.binary)
        return Reader(self.toks[key])

    def subtypes(self):
        """ACIS nummeriert alle Subtyp-Blöcke '{ ... }' in Dateireihenfolge
        (verschachtelte mitgezählt, '{ ref n }' selbst nicht). '{ ref n }'
        verweist auf Block Nr. n – geteilte Kurven/Flächen werden so nur
        einmal gespeichert."""
        if self._subtypes is None:
            table = []
            for rec in self.records:
                t = self.reader(rec).t
                for k, x in enumerate(t):
                    if x.kind == "open":
                        nxt = t[k + 1] if k + 1 < len(t) else None
                        if not (nxt is not None and nxt.kind == "str"
                                and nxt.value == "ref"):
                            table.append((rec, k))
            self._subtypes = table
        return self._subtypes

    def resolve(self, r: Reader) -> Reader:
        """Steht r auf '{ ref n }', einen Leser auf den Block n liefern."""
        t = r.t
        i = r.i
        if (i + 2 < len(t) and t[i].kind == "open" and t[i + 1].kind == "str"
                and t[i + 1].value == "ref"):
            n = int(t[i + 2].value)
            table = self.subtypes()
            if 0 <= n < len(table):
                rec, k = table[n]
                nr = Reader(self.reader(rec).t)
                nr.i = k
                return nr
        return r


def load_acis(data, binary: bool) -> AcisModel:
    if binary:
        b = sab.parse_sab(data)
    else:
        b = sat.parse_sat(data)
    units = getattr(b.header, "units_in_mm", 1.0) or 1.0
    return AcisModel(list(b.entities), binary, units)


def rec_type(rec) -> str:
    return rec.name


# --------------------------------------------------------------------------
#  Geometrie: ACIS-Kurven / Flächen -> OpenCascade
# --------------------------------------------------------------------------
def P(v):
    return gp_Pnt(*v)


def D(v):
    return gp_Dir(*v)


def _norm(v):
    l = math.sqrt(sum(c * c for c in v))
    return l, tuple(c / l for c in v) if l > 0 else v


def _cross(a, b):
    return (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2],
            a[0] * b[1] - a[1] * b[0])


def _sub(a, b):
    return tuple(x - y for x, y in zip(a, b))


def _dot(a, b):
    return sum(x * y for x, y in zip(a, b))


def find_spline_block(r: Reader):
    """Sucht im Subtyp-Block das erste 'nubs'/'nurbs' (bs3-Daten)."""
    for k in range(r.i, len(r.t)):
        tk = r.t[k]
        if tk.kind == "str" and tk.value in ("nubs", "nurbs"):
            r.i = k + 1
            return tk.value == "nurbs"
    return None


def _skip_words(r: Reader, n: int):
    """überspringt n Nicht-Zahl-Token (open/closed/periodic/none/...)."""
    skipped = 0
    while skipped < n:
        tk = r.peek()
        if tk is None:
            return
        if tk.kind in ("str", "bool"):
            r.i += 1
            skipped += 1
        else:
            return


def _read_knots(r: Reader, n_distinct: int):
    knots, mults = [], []
    for _ in range(n_distinct):
        knots.append(r.num())
        mults.append(int(round(r.num())))
    return knots, mults


def _occ_mults(mults, deg):
    """ACIS speichert Endmultiplizität = Grad, OCC erwartet Grad+1."""
    m = list(mults)
    if m[0] == deg:
        m[0] += 1
    if m[-1] == deg:
        m[-1] += 1
    return m


def read_bs3_curve(r: Reader):
    rational = find_spline_block(r)
    if rational is None:
        raise ValueError("keine Spline-Daten gefunden")
    deg = int(r.num())
    _skip_words(r, 1)                       # open/closed/periodic
    nk = int(r.num())
    knots, mults = _read_knots(r, nk)
    mults = _occ_mults(mults, deg)
    npoles = sum(mults) - deg - 1
    poles, weights = [], []
    for _ in range(npoles):
        poles.append((r.num(), r.num(), r.num()))
        if rational:
            weights.append(r.num())
    a_p = TColgp_Array1OfPnt(1, npoles)
    for i, p in enumerate(poles):
        a_p.SetValue(i + 1, P(p))
    a_k = TColStd_Array1OfReal(1, nk)
    a_m = TColStd_Array1OfInteger(1, nk)
    for i, (k, m) in enumerate(zip(knots, mults)):
        a_k.SetValue(i + 1, k)
        a_m.SetValue(i + 1, m)
    if rational:
        a_w = TColStd_Array1OfReal(1, npoles)
        for i, w in enumerate(weights):
            a_w.SetValue(i + 1, w)
        return Geom_BSplineCurve(a_p, a_w, a_k, a_m, deg)
    return Geom_BSplineCurve(a_p, a_k, a_m, deg)


def read_bs3_surface(r: Reader, swap: bool):
    rational = find_spline_block(r)
    if rational is None:
        raise ValueError("keine Spline-Daten gefunden")
    du, dv = int(r.num()), int(r.num())
    _skip_words(r, 4)                       # closure u/v, singularity u/v
    nku, nkv = int(r.num()), int(r.num())
    ku, mu = _read_knots(r, nku)
    kv, mv = _read_knots(r, nkv)
    mu, mv = _occ_mults(mu, du), _occ_mults(mv, dv)
    nu, nv = sum(mu) - du - 1, sum(mv) - dv - 1
    pts = []
    for _ in range(nu * nv):
        p = (r.num(), r.num(), r.num())
        w = r.num() if rational else 1.0
        pts.append((p, w))
    a_p = TColgp_Array2OfPnt(1, nu, 1, nv)
    a_w = TColStd_Array2OfReal(1, nu, 1, nv)
    for idx, (p, w) in enumerate(pts):
        if swap:   # u läuft innen
            iu, iv = idx % nu, idx // nu
        else:      # v läuft innen
            iu, iv = idx // nv, idx % nv
        a_p.SetValue(iu + 1, iv + 1, P(p))
        a_w.SetValue(iu + 1, iv + 1, w)

    def arr(vals, cls):
        a = cls(1, len(vals))
        for i, v in enumerate(vals):
            a.SetValue(i + 1, v)
        return a

    return Geom_BSplineSurface(
        a_p, a_w, arr(ku, TColStd_Array1OfReal), arr(kv, TColStd_Array1OfReal),
        arr(mu, TColStd_Array1OfInteger), arr(mv, TColStd_Array1OfInteger),
        du, dv)


def make_curve(model: AcisModel, rec):
    """Gibt (Geom_Curve, is_line) zurück oder (None, None)."""
    name = rec_type(rec)
    r = model.reader(rec)
    r.ptr()  # history
    if name.endswith("straight-curve"):
        o, d = r.vec(), r.vec()
        l, dn = _norm(d)
        return Geom_Line(P(o), D(dn)), ("line", l)
    if name.endswith("ellipse-curve"):
        c, n, maj = r.vec(), r.vec(), r.vec()
        ratio = r.num()
        R, xd = _norm(maj)
        ax = gp_Ax2(P(c), D(n), D(xd))
        if abs(ratio - 1.0) < 1e-12:
            return Geom_Circle(ax, R), ("circle", 1.0)
        return Geom_Ellipse(ax, R, R * ratio), ("ellipse", 1.0)
    if name.endswith("intcurve-curve"):
        # reversed: Kurvenparameter t entspricht -u der Spline-Daten
        neg = r.bool()
        return read_bs3_curve(model.resolve(r)), ("spline", 1.0, neg)
    return None, None


def _surface_candidates(model: AcisModel, rec):
    """Erzeugt eine oder mehrere Interpretationen der Fläche (bei unklaren
    Vorzeichenkonventionen wird später die am besten passende gewählt)."""
    name = rec_type(rec)
    r = model.reader(rec)
    r.ptr()
    if name.endswith("plane-surface"):
        o, n, u = r.vec(), r.vec(), r.vec()
        if math.sqrt(_dot(u, u)) < 1e-12:
            return [Geom_Plane(P(o), D(n))]
        return [Geom_Plane(gp_Ax3(P(o), D(n), D(u)))]
    if name.endswith("cone-surface"):
        c, n, maj = r.vec(), r.vec(), r.vec()
        ratio = r.num()
        r.interval(); r.interval()
        sin_a, cos_a = r.num(), r.num()
        R, xd = _norm(maj)
        ax = gp_Ax3(P(c), D(n), D(xd))
        if abs(sin_a) < 1e-12:
            if abs(ratio - 1.0) < 1e-9:
                return [Geom_CylindricalSurface(ax, R)]
            ell = Geom_Ellipse(gp_Ax2(P(c), D(n), D(xd)), R, R * ratio)
            return [Geom_SurfaceOfLinearExtrusion(ell, gp_Dir(*n))]
        ang = math.atan2(abs(sin_a), abs(cos_a))
        cands = []
        for a in (ang, -ang):
            if abs(a) < math.pi / 2 - 1e-9:
                cands.append(Geom_ConicalSurface(ax, a, R))
        return cands
    if name.endswith("sphere-surface"):
        c = r.vec()
        rad = r.num()
        uvo, pole = r.vec(), r.vec()
        _, uvo = _norm(uvo)
        _, pole = _norm(pole)
        return [Geom_SphericalSurface(gp_Ax3(P(c), D(pole), D(uvo)), abs(rad))]
    if name.endswith("torus-surface"):
        c, n = r.vec(), r.vec()
        R, rr = r.num(), r.num()
        uvo = r.vec()
        _, uvo = _norm(uvo)
        return [Geom_ToroidalSurface(gp_Ax3(P(c), D(n), D(uvo)), abs(R), abs(rr))]
    if name.endswith("spline-surface"):
        r.bool()
        r = model.resolve(r)
        # Prozedurale Flächen (z.B. Verrundungen 'rb_blend_spl_sur') enthalten
        # zuerst Hilfskurven; die Flächen-Näherung steht weiter hinten.
        # Daher jeden Spline-Block probieren und später den passendsten nehmen.
        starts = [k for k in range(r.i, len(r.t))
                  if r.t[k].kind == "str" and r.t[k].value in ("nubs", "nurbs")]
        cands = []
        for start in starts:
            for swap in (False, True):
                r.i, r._pending = start, []
                try:
                    cands.append(read_bs3_surface(r, swap))
                except Exception:
                    pass
        return cands
    return []


def surface_fit(surf, points) -> float:
    worst = 0.0
    for p in points:
        proj = GeomAPI_ProjectPointOnSurf(P(p), surf)
        if proj.NbPoints() == 0:
            return math.inf
        worst = max(worst, proj.LowerDistance())
    return worst


# --------------------------------------------------------------------------
#  Topologie: ACIS body -> TopoDS_Shape
# --------------------------------------------------------------------------
class BodyBuilder:
    def __init__(self, model: AcisModel, warn):
        self.m = model
        self.warn = warn
        self.bb = BRep_Builder()
        self.vertices = {}     # id(acis vertex) -> TopoDS_Vertex
        self.edges = {}        # id(acis edge) -> (TopoDS_Edge, reversed_vs_acis)
        self.points = {}

    # --- einfache Zugriffe auf Datensätze --------------------------------
    def fields(self, rec, n_ptrs_before=0):
        return self.m.reader(rec)

    def vertex_point(self, vrec):
        key = id(vrec)
        if key in self.points:
            return self.points[key]
        r = self.m.reader(vrec)
        r.ptr()                       # history
        r.ptr()                       # edge
        if r.peek().kind == "num":    # SAB: Referenzzähler
            r.num()
        prec = r.ptr()
        pr = self.m.reader(prec)
        pr.ptr()
        p = pr.vec()
        self.points[key] = p
        return p

    def vertex(self, vrec):
        key = id(vrec)
        if key not in self.vertices:
            p = self.vertex_point(vrec)
            v = TopoDS.Vertex_s(BRepLib_MakeVertex(p))
            self.vertices[key] = v
        return self.vertices[key]

    # --- Kanten ----------------------------------------------------------
    def edge(self, erec):
        key = id(erec)
        if key in self.edges:
            return self.edges[key]
        r = self.m.reader(erec)
        r.ptr()
        v1 = r.ptr(); t1 = r.num()
        v2 = r.ptr(); t2 = r.num()
        r.ptr()                       # coedge
        crec = r.ptr()
        reversed_ = r.bool()
        p1, p2 = self.vertex_point(v1), self.vertex_point(v2)
        V1, V2 = self.vertex(v1), self.vertex(v2)

        curve, info = (None, None)
        if crec is not None:
            try:
                curve, info = make_curve(self.m, crec)
            except Exception as ex:
                self.warn(f"Kurve {rec_type(crec)} nicht lesbar ({ex})")
        if curve is None:
            if crec is not None:
                self.warn(f"Kurventyp '{rec_type(crec)}' wird als Gerade angenähert")
            occ = BRepBuilderAPI_MakeEdge(V1, V2)
            res = (occ.Edge(), False)
            self.edges[key] = res
            return res

        # ACIS: bei 'reversed' bezieht sich der Parameterbereich auf die
        # umgekehrte Kurve -> Kurvenparameter = -t, Startpunkt = end_vertex.
        # Eine umgekehrte intcurve wirkt genauso (Parameter -u) -> XOR.
        if info and len(info) > 2 and info[2]:
            reversed_ = not reversed_
        if reversed_:
            a, b, Va, Vb, pa, pb = -t2, -t1, V2, V1, p2, p1
        else:
            a, b, Va, Vb, pa, pb = t1, t2, V1, V2, p1, p2
        if info and info[0] == "line":
            a, b = a * info[1], b * info[1]

        def ok(par, pt):
            q = curve.Value(par)
            return q.Distance(P(pt)) < 1e-4 * max(1.0, abs(par))

        if not (ok(a, pa) and ok(b, pb)):
            # Parameter durch Projektion bestimmen
            def proj(pt):
                pc = GeomAPI_ProjectPointOnCurve(P(pt), curve)
                return pc.LowerDistanceParameter() if pc.NbPoints() else None
            pa_, pb_ = proj(pa), proj(pb)
            if pa_ is not None and pb_ is not None:
                if curve.IsPeriodic() and pb_ <= pa_ + 1e-9:
                    pb_ += curve.Period()
                a, b = pa_, pb_
        # ACIS-Splines sind Näherungen: Endpunkte können wenige µm neben dem
        # Eckpunkt liegen -> Eckpunkt-Toleranz entsprechend vergrößern
        for V, par in ((Va, a), (Vb, b)):
            d = curve.Value(par).Distance(BRep_Tool.Pnt_s(V))
            if d > BRep_Tool.Tolerance_s(V) and d < 1e-2:
                self.bb.UpdateVertex(V, d * 1.5)
        mk = BRepBuilderAPI_MakeEdge(curve, Va, Vb, a, b)
        if not mk.IsDone():
            self.warn("Kante konnte nicht exakt erzeugt werden – Gerade als Ersatz")
            mk = BRepBuilderAPI_MakeEdge(V1, V2)
            res = (mk.Edge(), False)
        else:
            res = (mk.Edge(), reversed_)
        self.edges[key] = res
        return res

    # --- Schleifen / Flächen ---------------------------------------------
    def loop_coedges(self, lrec):
        r = self.m.reader(lrec)
        r.ptr()
        r.ptr()                       # next loop
        first = r.ptr()
        out, c, guard = [], first, 0
        while c is not None and guard < 100000:
            out.append(c)
            cr = self.m.reader(c)
            cr.ptr()
            c = cr.ptr()             # next coedge
            guard += 1
            if c is first:
                break
        return out

    def coedge_info(self, crec):
        r = self.m.reader(crec)
        r.ptr()
        r.ptr(); r.ptr(); r.ptr()    # next, prev, partner
        erec = r.ptr()
        rev = r.bool()
        return erec, rev

    def face(self, frec):
        r = self.m.reader(frec)
        r.ptr()
        r.ptr()                        # next face
        lrec = r.ptr()
        r.ptr(); r.ptr()               # shell, subshell
        srec = r.ptr()
        f_rev = r.bool()

        loops = []
        while lrec is not None:
            loops.append(lrec)
            lr = self.m.reader(lrec)
            lr.ptr()
            lrec = lr.ptr()

        wires, pts = [], []
        for l in loops:
            w = TopoDS_Wire()
            self.bb.MakeWire(w)
            for c in self.loop_coedges(l):
                erec, c_rev = self.coedge_info(c)
                e, e_rev = self.edge(erec)
                pts.append(self.vertex_point(self.m.reader(erec).t[1].value))
                oe = e.Reversed() if (c_rev != e_rev) else e
                self.bb.Add(w, oe)
            w.Closed(True)
            wires.append(w)

        surf = None
        if srec is not None:
            # Punkte entlang aller Randkanten: damit wird geprüft, welche
            # Flächen-Interpretation wirklich zu den Kanten passt
            samples = self._edge_samples(wires) or pts
            try:
                cands = _surface_candidates(self.m, srec)
            except Exception as ex:
                cands = []
                self.warn(f"Fläche {rec_type(srec)} nicht lesbar ({ex})")
            if cands:
                surf = min(cands, key=lambda s: surface_fit(s, samples)) \
                    if len(cands) > 1 else cands[0]
                # Analytische Flächen sind exakt; Abweichungen stammen von
                # genäherten Randkurven (ACIS speichert Übergangskurven nur
                # als Näherung) -> bis FIT_TOL tolerieren
                if surface_fit(surf, samples) > FIT_TOL:
                    surf = None
            if surf is None and rec_type(srec).endswith("spline-surface"):
                surf = self._blend_surface(srec, samples)
            if surf is None:
                self.warn(f"Flächentyp '{rec_type(srec)}' nicht lesbar – "
                          "Fläche wird aus dem Rand angenähert")

        if surf is None:
            face = self._filling_face(wires)
        else:
            face = TopoDS_Face()
            self.bb.MakeFace(face, surf, 1e-6)
            for w in wires:
                self.bb.Add(face, w)
            sf = ShapeFix_Shape(face)
            sf.Perform()
            face = sf.Shape()
        if face is None:
            return None
        return face.Reversed() if f_rev else face

    def _edge_samples(self, wires, n=12):
        from OCP.BRepAdaptor import BRepAdaptor_Curve
        from OCP.TopAbs import TopAbs_EDGE
        pts = []
        for w in wires:
            exp = TopExp_Explorer(w, TopAbs_EDGE)
            while exp.More():
                try:
                    ad = BRepAdaptor_Curve(TopoDS.Edge_s(exp.Current()))
                    a, b = ad.FirstParameter(), ad.LastParameter()
                    for k in range(n + 1):
                        p = ad.Value(a + (b - a) * k / n)
                        pts.append((p.X(), p.Y(), p.Z()))
                except Exception:
                    pass
                exp.Next()
        return pts

    def _blend_surface(self, srec, samples):
        """Verrundung mit konstantem Radius ('rolling ball' blend), deren
        Fläche ACIS nicht speichert: Sie ist ein Rohr mit Radius R um die
        Bahn des Kugelmittelpunkts. Die Bahn ist eine der im Datensatz
        enthaltenen Spline-Kurven: die, zu der alle Randpunkte denselben
        Abstand R haben."""
        from OCP.GeomFill import GeomFill_Pipe
        r = self.m.reader(srec)
        r.ptr()
        r.bool()
        r = self.m.resolve(r)
        toks = r.t
        if not any(t.kind == "str" and "blend" in t.value for t in toks):
            return None
        best = None
        for k in range(r.i, len(toks)):
            tk = toks[k]
            if not (tk.kind == "str" and tk.value in ("nubs", "nurbs")):
                continue
            r.i, r._pending = k, []
            try:
                crv = read_bs3_curve(r)
            except Exception:
                continue
            ds = []
            for p in samples:
                pc = GeomAPI_ProjectPointOnCurve(P(p), crv)
                if pc.NbPoints() == 0:
                    ds = None
                    break
                ds.append(pc.LowerDistance())
            if not ds:
                continue
            # Radius = größter Abstand: die genäherten Kurven weichen nach
            # innen ab, die exakten Stellen liegen beim echten Radius
            R = max(ds)
            spread = max(ds) - min(ds)
            if R > 1e-6 and (best is None or spread < best[0]):
                best = (spread, R, crv)
        # Bahn und Randkurven sind ACIS-Näherungen -> Streuung tolerieren
        if best is None or best[0] > min(0.5 * best[1], 2 * FIT_TOL):
            return None
        R = best[1]
        try:
            pipe = GeomFill_Pipe(best[2], R)
            pipe.Perform(1e-4, False)
            surf = pipe.Surface()
        except Exception:
            return None
        if surface_fit(surf, samples) > FIT_TOL:
            return None
        return surf

    def _filling_face(self, wires):
        try:
            fill = BRepOffsetAPI_MakeFilling()
            from OCP.TopAbs import TopAbs_EDGE
            exp = TopExp_Explorer(wires[0], TopAbs_EDGE)
            while exp.More():
                fill.Add(TopoDS.Edge_s(exp.Current()), GeomAbs_C0)
                exp.Next()
            fill.Build()
            return fill.Shape()
        except Exception as ex:
            self.warn(f"Ersatzfläche fehlgeschlagen ({ex}) – Fläche fehlt")
            return None

    # --- Körper ----------------------------------------------------------
    def body(self, brec):
        r = self.m.reader(brec)
        r.ptr()
        lump = r.ptr()
        r.ptr()                         # wire
        trec = r.ptr()
        solids = []
        while lump is not None:
            lr = self.m.reader(lump)
            lr.ptr()
            next_lump = lr.ptr()
            shell = lr.ptr()
            while shell is not None:
                sr = self.m.reader(shell)
                sr.ptr()
                next_shell = sr.ptr()
                sr.ptr()                # subshell
                frec = sr.ptr()
                faces = []
                while frec is not None:
                    try:
                        f = self.face(frec)
                    except Exception as ex:
                        f = None
                        self.warn(f"Eine Fläche konnte nicht erzeugt werden ({ex}) "
                                  "– Körper wird ohne sie exportiert")
                    if f is not None:
                        faces.append(f)
                    fr = self.m.reader(frec)
                    fr.ptr()
                    frec = fr.ptr()
                if faces:
                    solids.append(self._make_solid(faces))
                shell = next_shell
            lump = next_lump
        shape = solids[0] if len(solids) == 1 else _compound(solids)
        if trec is not None:
            shape = apply_trsf(shape, acis_transform(self.m, trec))
        return shape

    def _make_solid(self, faces):
        sh = TopoDS_Shell()
        self.bb.MakeShell(sh)
        for f in faces:
            self.bb.Add(sh, f)
        fs = ShapeFix_Shell(sh)
        fs.Perform()
        sh2 = fs.Shell()
        if sh2.Closed() or BRep_Tool.IsClosed_s(sh2):
            try:
                solid = BRepBuilderAPI_MakeSolid(sh2).Solid()
                fx = ShapeFix_Solid(solid)
                fx.Perform()
                solid = fx.Solid()
                if BRepCheck_Analyzer(solid).IsValid() and _volume(solid) > 0:
                    return solid
            except Exception:
                pass
        # Rückfall: Flächen nähen
        sew = BRepBuilderAPI_Sewing(1e-4)
        for f in faces:
            sew.Add(f)
        sew.Perform()
        sewn = sew.SewedShape()
        exp = TopExp_Explorer(sewn, TopAbs_SHELL)
        if exp.More():
            shell = TopoDS.Shell_s(exp.Current())
            try:
                solid = BRepBuilderAPI_MakeSolid(shell).Solid()
                fx = ShapeFix_Solid(solid)
                fx.Perform()
                solid = fx.Solid()
                if _volume(solid) < 0:
                    solid.Reverse()
                return solid
            except Exception:
                pass
        self.warn("Körper ist nicht geschlossen – wird als Flächenverband exportiert")
        return sewn


def BRepLib_MakeVertex(p):
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeVertex
    return BRepBuilderAPI_MakeVertex(P(p)).Vertex()


def _volume(shape) -> float:
    g = GProp_GProps()
    BRepGProp.VolumeProperties_s(shape, g)
    return g.Mass()


def _compound(shapes):
    c = TopoDS_Compound()
    b = BRep_Builder()
    b.MakeCompound(c)
    for s in shapes:
        b.Add(c, s)
    return c


def acis_transform(model: AcisModel, trec):
    """ACIS transform -> 4x4 Liste (Zeilen) für Punkte p' = p*R*s + t."""
    r = model.reader(trec)
    vals = []
    while len(vals) < 13 and r.peek() is not None:
        tk = r.peek()
        if tk.kind in ("num", "vec"):
            vals.append(r.num())
        elif tk.kind == "str" and " " in tk.value:   # SAB: Literal-String
            vals.extend(float(x) for x in tk.value.split()[:12])
            r.i += 1
        else:
            r.i += 1
    rot = vals[0:9]
    t = vals[9:12]
    s = vals[12] if len(vals) > 12 else 1.0
    # ACIS speichert Zeilenvektoren: p' = p * M  -> transponieren für gp
    m = [[rot[0] * s, rot[3] * s, rot[6] * s, t[0]],
         [rot[1] * s, rot[4] * s, rot[7] * s, t[1]],
         [rot[2] * s, rot[5] * s, rot[8] * s, t[2]]]
    return m


def apply_trsf(shape, m):
    ident = [[1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, 0]]
    if all(abs(m[i][j] - ident[i][j]) < 1e-12 for i in range(3) for j in range(4)):
        return shape
    tr = gp_Trsf()
    # gp_Trsf darf nur Rotation + gleichförmige Skalierung enthalten
    sx = math.sqrt(sum(m[i][0] ** 2 for i in range(3)))
    try:
        tr.SetValues(m[0][0] / sx, m[0][1] / sx, m[0][2] / sx, m[0][3],
                     m[1][0] / sx, m[1][1] / sx, m[1][2] / sx, m[1][3],
                     m[2][0] / sx, m[2][1] / sx, m[2][2] / sx, m[2][3])
        if abs(sx - 1.0) > 1e-12:
            sc = gp_Trsf()
            sc.SetScale(gp_Pnt(0, 0, 0), sx)
            tr = tr.Multiplied(sc)
        return BRepBuilderAPI_Transform(shape, tr, True).Shape()
    except Exception:
        from OCP.BRepBuilderAPI import BRepBuilderAPI_GTransform
        g = gp_GTrsf()
        for i in range(3):
            for j in range(4):
                g.SetValue(i + 1, j + 1, m[i][j])
        return BRepBuilderAPI_GTransform(shape, g, True).Shape()


def matrix44_to_rows(mx: Matrix44):
    # ezdxf Matrix44: Zeilenvektoren, Translation in Zeile 3
    rows = [list(mx.get_row(i)) for i in range(4)]
    return [[rows[0][0], rows[1][0], rows[2][0], rows[3][0]],
            [rows[0][1], rows[1][1], rows[2][1], rows[3][1]],
            [rows[0][2], rows[1][2], rows[2][2], rows[3][2]]]


def acis_to_shapes(data, binary: bool, warn):
    model = load_acis(data, binary)
    shapes = []
    for rec in model.records:
        if rec_type(rec) == "body":
            bb = BodyBuilder(model, warn)
            shapes.append(bb.body(rec))
    if abs(model.units_mm - 1.0) > 1e-12 and model.units_mm > 0:
        pass  # Einheit wird vom Aufrufer per --scale behandelt
    return shapes


# --------------------------------------------------------------------------
#  Eingabedateien
# --------------------------------------------------------------------------
def find_oda() -> str | None:
    """Sucht ODAFileConverter.exe (auch versionierte Ordner wie
    'ODAFileConverter 27.10.0'). Umgebungsvariable ODAFC_EXE hat Vorrang."""
    import glob
    env = os.environ.get("ODAFC_EXE")
    if env and os.path.isfile(env):
        return env
    hits = []
    for base in (os.environ.get("ProgramFiles", r"C:\Program Files"),
                 os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"),
                 os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs")):
        hits += glob.glob(os.path.join(base, "ODA", "ODAFileConverter*",
                                       "ODAFileConverter.exe"))
    return sorted(hits)[-1] if hits else None


def dwg_to_dxf(path: str) -> str:
    from ezdxf.addons import odafc
    exe = find_oda()
    if exe:
        ezdxf.options.set("odafc-addon", "win_exec_path", f'"{exe}"')
    if not odafc.is_installed():
        raise SystemExit(
            "DWG kann nicht direkt gelesen werden.\n"
            "  Möglichkeit 1: In ZWCAD 'Speichern unter' -> Dateityp DXF (2018) und "
            "die DXF hier verwenden.\n"
            "  Möglichkeit 2: ODA File Converter installieren "
            "(https://www.opendesign.com/guestfiles/oda_file_converter).")
    tmp = os.path.join(tempfile.mkdtemp(), "converted.dxf")
    odafc.convert(path, tmp, version="R2018", replace=True)
    return tmp


def collect_from_dxf(path: str, warn):
    doc = ezdxf.readfile(path)
    insunits = doc.header.get("$INSUNITS", 4)
    found = []   # (name, layer, shape)

    def walk(layout, mx: Matrix44 | None, prefix: str, depth=0):
        if depth > 20:
            return
        for e in layout:
            t = e.dxftype()
            if t in SOLID_TYPES:
                data = e.sab if e.has_binary_data else e.sat
                if not data:
                    warn(f"{t} {e.dxf.handle}: keine ACIS-Daten (Proxy?)")
                    continue
                w = warn
                if t not in ("3DSOLID", "BODY"):   # Flächen sind immer offen
                    w = lambda m: None if "nicht geschlossen" in m else warn(m)
                try:
                    shapes = acis_to_shapes(data, e.has_binary_data, w)
                except Exception as ex:
                    warn(f"{t} {e.dxf.handle}: Fehler beim Konvertieren: {ex}")
                    continue
                for k, s in enumerate(shapes):
                    if mx is not None:
                        s = apply_trsf(s, matrix44_to_rows(mx))
                    nm = f"{prefix}{e.dxf.layer}_{t}_{e.dxf.handle}"
                    if len(shapes) > 1:
                        nm += f"_{k + 1}"
                    found.append((nm, e.dxf.layer, s))
            elif t == "INSERT":
                blk = doc.blocks.get(e.dxf.name)
                if blk is None:
                    continue
                m = e.matrix44()
                if mx is not None:
                    m = m @ mx
                walk(blk, m, f"{prefix}{e.dxf.name}/", depth + 1)

    walk(doc.modelspace(), None, "")
    return found, insunits


def collect_from_sat(path: str, warn):
    with open(path, "rb") as f:
        raw = f.read()
    binary = raw.startswith(b"ACIS BinaryFile")
    data = raw if binary else raw.decode("latin-1").splitlines()
    shapes = acis_to_shapes(data, binary, warn)
    base = os.path.splitext(os.path.basename(path))[0]
    return [(f"{base}_{i + 1}", "0", s) for i, s in enumerate(shapes)], 4


# --------------------------------------------------------------------------
#  STEP schreiben
# --------------------------------------------------------------------------
def write_step(items, out_path: str, scale: float):
    doc = TDocStd_Document(TCollection_ExtendedString("XmlOcaf"))
    st = XCAFDoc_DocumentTool.ShapeTool_s(doc.Main())
    for name, layer, shape in items:
        if abs(scale - 1.0) > 1e-12:
            tr = gp_Trsf()
            tr.SetScale(gp_Pnt(0, 0, 0), scale)
            shape = BRepBuilderAPI_Transform(shape, tr, True).Shape()
        lbl = st.AddShape(shape, False)
        TDataStd_Name.Set_s(lbl, TCollection_ExtendedString(name))
    Interface_Static.SetCVal_s("write.step.schema", "AP214IS")
    Interface_Static.SetCVal_s("write.step.unit", "MM")
    w = STEPCAFControl_Writer()
    w.SetNameMode(True)
    if not w.Transfer(doc, STEPControl_AsIs):
        raise SystemExit("STEP-Übertragung fehlgeschlagen")
    if w.Write(out_path) != IFSelect_RetDone:
        raise SystemExit(f"Konnte {out_path} nicht schreiben")


UNIT_TO_MM = {0: 1.0, 1: 25.4, 2: 304.8, 4: 1.0, 5: 10.0, 6: 1000.0, 14: 100.0}


def main(argv=None):
    ap = argparse.ArgumentParser(description="3D-Körper aus DXF/DWG/SAT nach STEP")
    ap.add_argument("input", help=".dxf, .dwg, .sat oder .sab")
    ap.add_argument("-o", "--output", help="Ausgabe .step (Standard: neben Eingabe)")
    ap.add_argument("--scale", type=float, default=None,
                    help="Faktor nach mm (Standard: aus $INSUNITS der Zeichnung)")
    a = ap.parse_args(argv)

    inp = a.input
    ext = os.path.splitext(inp)[1].lower()
    if ext in (".dwl", ".dwl2"):
        dwg = os.path.splitext(inp)[0] + ".dwg"
        msg = (f"'{os.path.basename(inp)}' ist nur eine Sperrdatei (Benutzer/PC/Zeit, "
               "solange die Zeichnung offen ist) und enthält keine Geometrie.")
        if os.path.exists(dwg):
            log(msg + f"\nVerwende stattdessen {dwg}")
            inp, ext = dwg, ".dwg"
        else:
            raise SystemExit(msg + " Bitte die .dwg oder .dxf angeben.")

    warnings: list[str] = []

    def warn(m):
        if m not in warnings:
            warnings.append(m)
            log("  Warnung: " + m)

    log(f"Lese {inp} ...")
    if ext == ".dwg":
        items, units = collect_from_dxf(dwg_to_dxf(inp), warn)
    elif ext == ".dxf":
        items, units = collect_from_dxf(inp, warn)
    elif ext in (".sat", ".sab", ".asat", ".asab"):
        items, units = collect_from_sat(inp, warn)
    else:
        raise SystemExit(f"Unbekanntes Format: {ext}")

    if not items:
        raise SystemExit(
            "Keine 3D-Körper (3DSOLID/BODY/SURFACE/REGION) gefunden.\n"
            "Hinweis: Linien/Polylinien sind keine Volumen. Mit EXTRUDIEREN o.ä. "
            "in ZWCAD zuerst Körper erzeugen.")

    scale = a.scale if a.scale is not None else UNIT_TO_MM.get(units, 1.0)
    out = a.output or os.path.splitext(inp)[0] + ".step"
    log(f"{len(items)} Körper gefunden:")
    for name, layer, shape in items:
        nf = 0
        exp = TopExp_Explorer(shape, TopAbs_FACE)
        while exp.More():
            nf += 1
            exp.Next()
        valid = BRepCheck_Analyzer(shape).IsValid()
        vol = abs(_volume(shape)) * scale ** 3
        log(f"  - {name}: {nf} Flächen, Volumen {vol:.3f} mm³, "
            f"{'gültig' if valid else 'NICHT gültig (trotzdem exportiert)'}")
    write_step(items, out, scale)
    log(f"STEP geschrieben: {out}")
    if warnings:
        log(f"{len(warnings)} Warnung(en) – Ergebnis bitte prüfen.")


if __name__ == "__main__":
    main()
