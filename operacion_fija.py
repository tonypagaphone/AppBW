# -*- coding: utf-8 -*-
"""Flujo de recargas automáticas en día fijo del mes (versión simple).

Es el mismo proceso que el flujo original, con dos cambios:

1. Revisión: en lugar de "última recarga + 29 días", una línea entra cuando el
   día de la ventana es su día fijo, tomado de la hoja "DiaFijo" (la llena el
   usuario: msisdn, iccid, diaRecarga). Al final se quitan las canceladas y las
   de no procede (salvo que tengan una recarga más reciente en Renewals, que
   significa que se reactivaron).

2. Recargas del día: igual que antes (pasa de Next Renewals a Renewals), y el
   archivo descargable incluye además las líneas que NO se deben recargar ese
   día, con su motivo (no procede o cancelada).

El código original (operacion_bwc.py) no se modifica; solo se reusan sus
funciones de carga y guardado.
"""

from datetime import datetime, timedelta
import io

import gspread
import pandas as pd
import pytz
from gspread_dataframe import get_as_dataframe
from unidecode import unidecode

from operacion_bwc import cargar_base_operativa, guardar_df, convertir_a_excel

HOJA_DIA_FIJO = "DiaFijo"
COLUMNAS_DIA_FIJO = ["msisdn", "iccid", "diaRecarga"]
DIA_MAXIMO = 28
# Para avisar de líneas con movimiento reciente que no están en DiaFijo.
DIAS_ACTIVIDAD_RECIENTE = 45

ZONA_MX = pytz.timezone("America/Mexico_City")

# Misma matriz que el flujo original.
BILLING_DAY_INCLUSIONS = {
    0: ["LUNES"],
    1: ["LUNES", "MARTES"],
    2: ["LUNES", "MARTES", "MIERCOLES"],
    3: ["LUNES", "MARTES", "MIERCOLES", "JUEVES"],
    4: ["LUNES", "MARTES", "MIERCOLES", "JUEVES", "VIERNES"],
    5: ["LUNES", "MARTES", "MIERCOLES", "JUEVES", "VIERNES"],
    6: ["LUNES", "MARTES", "MIERCOLES", "JUEVES", "VIERNES"],
    7: ["MARTES", "MIERCOLES", "JUEVES", "VIERNES"],
    8: ["MIERCOLES", "JUEVES", "VIERNES"],
    9: ["JUEVES", "VIERNES"],
    10: ["VIERNES"],
}

COLUMNAS_REVISION = [
    "nombre", "msisdn", "iccid",
    "fechaActivacion", "fechaRenovacionServicio",
    "fechaFacturacion", "codigoDistribuidora",
]


# ---------------------------------------------------------------------------
# Utilidades
# ---------------------------------------------------------------------------

def hoy_mx():
    return datetime.now(ZONA_MX).date()


def _norm(serie):
    """Identificador limpio: sin apóstrofe, sin espacios, sin '.0' ni 'nan'."""
    s = serie.astype("string").fillna("").str.replace("'", "", regex=False).str.strip()
    s = s.str.replace(r"\.0$", "", regex=True)
    return s.mask(s.str.lower().isin(["nan", "none", "<na>"]), "").astype(object)


def _norm_valor(valor):
    return _norm(pd.Series([valor])).iloc[0]


def _a_fecha(serie):
    """Convierte una columna de texto a fecha (Timestamp a medianoche)."""
    s = serie.astype("string").fillna("").str.replace("'", "", regex=False).str.strip()
    s = s.mask(s.str.lower().isin(["", "nan", "nat", "none", "<na>"]))
    try:
        r = pd.to_datetime(s, errors="coerce", format="mixed")
    except (TypeError, ValueError):
        r = pd.to_datetime(s, errors="coerce")
    return r.dt.normalize()


def _fecha_txt(fecha):
    if fecha is None or pd.isna(fecha):
        return ""
    fecha = pd.Timestamp(fecha)
    return "sin fecha" if fecha.year == 1900 else str(fecha.date())


def _col(df, nombre):
    if nombre in df.columns:
        return df[nombre]
    return pd.Series([None] * len(df), index=df.index, dtype=object)


def _limpiar_hoja(df):
    """Quita columnas 'Unnamed' y renglones vacíos que trae get_as_dataframe."""
    if df is None:
        return pd.DataFrame()
    df = df.loc[:, [c for c in df.columns if not str(c).startswith("Unnamed")]]
    return df.dropna(how="all").reset_index(drop=True)


def _max_por_identificador(df, col_fecha, sin_fecha=None):
    """(msisdn -> fecha máxima, iccid -> fecha máxima).

    Renglones sin fecha válida se descartan, o se cuentan con `sin_fecha`.
    """
    df = _limpiar_hoja(df)
    if df.empty:
        return {}, {}
    fechas = _a_fecha(df[col_fecha]) if col_fecha in df.columns else pd.Series(pd.NaT, index=df.index)
    t = pd.DataFrame({
        "msisdn": _norm(_col(df, "msisdn")),
        "iccid": _norm(_col(df, "iccid")),
        "fecha": fechas,
    })
    if sin_fecha is not None:
        t["fecha"] = t["fecha"].fillna(pd.Timestamp(sin_fecha))
    t = t.dropna(subset=["fecha"])
    por_msisdn = t[t["msisdn"] != ""].groupby("msisdn")["fecha"].max().to_dict()
    por_iccid = t[t["iccid"] != ""].groupby("iccid")["fecha"].max().to_dict()
    return por_msisdn, por_iccid


def _buscar_max(mapas, msisdn, iccid):
    por_msisdn, por_iccid = mapas
    fechas = [f for f in (por_msisdn.get(msisdn), por_iccid.get(iccid)) if f is not None and pd.notna(f)]
    return max(fechas) if fechas else None


# ---------------------------------------------------------------------------
# Hoja DiaFijo (la llena el usuario)
# ---------------------------------------------------------------------------

def cargar_dia_fijo(spreadsheet):
    """Lee la hoja DiaFijo; si no existe la crea vacía con sus encabezados."""
    try:
        ws = spreadsheet.worksheet(HOJA_DIA_FIJO)
    except gspread.exceptions.WorksheetNotFound:
        ws = spreadsheet.add_worksheet(title=HOJA_DIA_FIJO, rows=1000, cols=len(COLUMNAS_DIA_FIJO))
        ws.update([COLUMNAS_DIA_FIJO])
        return pd.DataFrame(columns=COLUMNAS_DIA_FIJO)
    df = _limpiar_hoja(get_as_dataframe(ws, dtype=str))
    for c in COLUMNAS_DIA_FIJO:
        if c not in df.columns:
            df[c] = None
    return df


def _leer_dias(dia_fijo_df):
    """Devuelve (lista de líneas con día válido, DataFrame de renglones con problema)."""
    lineas, problemas = [], []
    vistos = set()
    if dia_fijo_df.empty:
        return lineas, pd.DataFrame(columns=["msisdn", "iccid", "diaRecarga", "problema"])
    msisdns = _norm(dia_fijo_df["msisdn"])
    iccids = _norm(dia_fijo_df["iccid"])
    dias = pd.to_numeric(dia_fijo_df["diaRecarga"].astype("string").str.strip(), errors="coerce")
    for m, i, d, original in zip(msisdns, iccids, dias, dia_fijo_df["diaRecarga"]):
        if not m and not i:
            continue
        if pd.isna(d) or d < 1 or d > 31 or d != int(d):
            problemas.append({"msisdn": m, "iccid": i, "diaRecarga": original, "problema": "día inválido"})
            continue
        llave = i or m
        if llave in vistos:
            problemas.append({"msisdn": m, "iccid": i, "diaRecarga": original,
                              "problema": "repetida en DiaFijo (se usa la primera)"})
            continue
        vistos.add(llave)
        lineas.append({"msisdn": m, "iccid": i, "dia": min(int(d), DIA_MAXIMO)})
    return lineas, pd.DataFrame(problemas, columns=["msisdn", "iccid", "diaRecarga", "problema"])


# ---------------------------------------------------------------------------
# Datos de cada línea y su estado
# ---------------------------------------------------------------------------

def _info_lineas(data):
    """Datos más recientes de cada línea (Activations, Renewals, Si procede).

    Devuelve (por_iccid, por_msisdn) -> dict con nombre, ids originales,
    fechaActivacion, codigoDistribuidora y ultimaFecha.
    """
    partes = []
    for hoja, col_fecha in (("activations", "fechaActivacion"),
                            ("renewals", "fechaRenovacionServicio"),
                            ("si_procede_base", "fechaRenovacionServicio")):
        df = _limpiar_hoja(data[hoja])
        if df.empty:
            continue
        partes.append(pd.DataFrame({
            "msisdn": _norm(_col(df, "msisdn")),
            "iccid": _norm(_col(df, "iccid")),
            "msisdn_raw": _col(df, "msisdn"),
            "iccid_raw": _col(df, "iccid"),
            "nombre": _col(df, "nombre"),
            "fechaActivacion": _col(df, "fechaActivacion"),
            "codigoDistribuidora": _norm(_col(df, "codigoDistribuidora")),
            "fecha": _a_fecha(_col(df, col_fecha)),
        }))
    por_iccid, por_msisdn = {}, {}
    if not partes:
        return por_iccid, por_msisdn
    filas = pd.concat(partes, ignore_index=True)
    filas = filas.sort_values("fecha", na_position="first", kind="stable")
    for r in filas.itertuples(index=False):
        for mapa, llave in ((por_iccid, r.iccid), (por_msisdn, r.msisdn)):
            if not llave:
                continue
            info = mapa.setdefault(llave, {})
            # El renglón más reciente manda; los campos vacíos no borran datos.
            for campo in ("msisdn_raw", "iccid_raw", "nombre", "fechaActivacion", "codigoDistribuidora"):
                valor = getattr(r, campo)
                if valor is not None and pd.notna(valor) and str(valor).strip() != "":
                    info[campo] = valor
            if pd.notna(r.fecha):
                info["ultimaFecha"] = r.fecha
    return por_iccid, por_msisdn


def _buscar_info(info, msisdn, iccid):
    por_iccid, por_msisdn = info
    return por_iccid.get(iccid) if iccid in por_iccid else por_msisdn.get(msisdn)


def _mapas_estado(data):
    return {
        # Cancelación sin fecha legible cuenta como cancelada.
        "cancel": _max_por_identificador(data["cancelations"], "fechaCancelacion", sin_fecha="1900-01-01"),
        "no_procede": _max_por_identificador(data["no_procede_base"], "fechaRenovacionServicio"),
        "renewals": _max_por_identificador(data["renewals"], "fechaRenovacionServicio"),
    }


def _estado(mapas, msisdn, iccid):
    """Cancelada / no procede, salvo que tenga una recarga más reciente en Renewals."""
    ren = _buscar_max(mapas["renewals"], msisdn, iccid)
    canc = _buscar_max(mapas["cancel"], msisdn, iccid)
    np_ = _buscar_max(mapas["no_procede"], msisdn, iccid)
    cancelada = canc is not None and not (ren is not None and ren > canc)
    no_procede = np_ is not None and not (ren is not None and ren >= np_)
    return {"cancelada": cancelada, "no_procede": no_procede,
            "fechaCancelacion": canc, "fechaNoProcede": np_, "ultimaRenewal": ren}


def _mapa_dia_facturacion(data):
    day_df = _limpiar_hoja(data["billing_days"])
    if day_df.empty:
        return {}
    return dict(zip(
        _norm(day_df["codigoDistribuidora"]),
        day_df["diaFacturacion"].astype("string").fillna("").str.strip().str.upper(),
    ))


# ---------------------------------------------------------------------------
# 1. Revisión
# ---------------------------------------------------------------------------

def _revision(data, dia_fijo_df, first_day):
    first_day = pd.Timestamp(first_day).normalize()
    ventana = [first_day + timedelta(days=i) for i in range(11)]
    lunes_anterior = first_day - timedelta(days=7)
    dias_a_fechas = {
        "LUNES": lunes_anterior,
        "MARTES": lunes_anterior + timedelta(days=1),
        "MIERCOLES": lunes_anterior + timedelta(days=2),
        "JUEVES": lunes_anterior + timedelta(days=3),
        "VIERNES": lunes_anterior + timedelta(days=4),
    }

    lineas, problemas = _leer_dias(dia_fijo_df)
    info = _info_lineas(data)
    mapas = _mapas_estado(data)
    mapa_fact = _mapa_dia_facturacion(data)

    filas, quitadas, sin_datos = [], [], []
    for l in lineas:
        datos = _buscar_info(info, l["msisdn"], l["iccid"])
        if not datos:
            sin_datos.append({"msisdn": l["msisdn"], "iccid": l["iccid"],
                              "problema": "no aparece en Activations/Renewals/Si procede"})
            continue
        codigo = datos.get("codigoDistribuidora", "")
        dia_fact = mapa_fact.get(codigo)
        if dia_fact not in dias_a_fechas:
            sin_datos.append({"msisdn": l["msisdn"], "iccid": l["iccid"],
                              "problema": f"distribuidora '{codigo}' sin día de facturación en Day"})
            continue

        for i, dia in enumerate(ventana):
            if dia.day != l["dia"] or dia_fact not in BILLING_DAY_INCLUSIONS[i]:
                continue
            fila = {
                "nombre": unidecode(str(datos.get("nombre", ""))),
                "msisdn": datos.get("msisdn_raw", l["msisdn"]),
                "iccid": datos.get("iccid_raw", l["iccid"]),
                "fechaActivacion": datos.get("fechaActivacion", ""),
                "fechaRenovacionServicio": dia.date(),
                "fechaFacturacion": dias_a_fechas[dia_fact].date(),
                "codigoDistribuidora": codigo,
            }
            # Al final: quitar canceladas y no procede (salvo reactivadas).
            est = _estado(mapas, l["msisdn"], l["iccid"])
            if est["cancelada"] or est["no_procede"]:
                quitadas.append({
                    "msisdn": l["msisdn"], "nombre": fila["nombre"],
                    "fechaRenovacionServicio": dia.date(),
                    "motivo": "Cancelada" if est["cancelada"] else "No procede",
                    "fechaCancelacion": _fecha_txt(est["fechaCancelacion"]),
                    "fechaNoProcede": _fecha_txt(est["fechaNoProcede"]),
                    "ultimaRenewal": _fecha_txt(est["ultimaRenewal"]),
                })
            else:
                filas.append(fila)
            break

    revision = pd.DataFrame(filas, columns=COLUMNAS_REVISION)
    if not revision.empty:
        revision = revision.drop_duplicates(subset=["msisdn"], keep="first").reset_index(drop=True)

    # Aviso: líneas con movimiento reciente que no tienen día fijo.
    en_dia_fijo_m = {l["msisdn"] for l in lineas if l["msisdn"]}
    en_dia_fijo_i = {l["iccid"] for l in lineas if l["iccid"]}
    desde = first_day - timedelta(days=DIAS_ACTIVIDAD_RECIENTE)
    faltantes, vistos = [], set()
    for llave, d in list(info[0].items()) + list(info[1].items()):
        f = d.get("ultimaFecha")
        if f is None or f < desde:
            continue
        m = _norm_valor(d.get("msisdn_raw", ""))
        i = _norm_valor(d.get("iccid_raw", ""))
        if (m and m in en_dia_fijo_m) or (i and i in en_dia_fijo_i) or (m, i) in vistos:
            continue
        vistos.add((m, i))
        est = _estado(mapas, m, i)
        if est["cancelada"] or est["no_procede"]:
            continue
        faltantes.append({"msisdn": m, "iccid": i, "nombre": d.get("nombre", ""),
                          "codigoDistribuidora": d.get("codigoDistribuidora", ""),
                          "ultimaFecha": _fecha_txt(f)})

    avisos = {
        "quitadas": pd.DataFrame(quitadas),
        "problemas_dia_fijo": pd.concat([problemas, pd.DataFrame(sin_datos)], ignore_index=True),
        "sin_dia_fijo": pd.DataFrame(faltantes),
    }
    return revision, avisos


def generar_revision_fija(first_renewal_day):
    """Excel de revisión (mismas columnas que el flujo original). No escribe nada."""
    data = cargar_base_operativa()
    dia_fijo_df = cargar_dia_fijo(data["spreadsheet"])
    revision, avisos = _revision(data, dia_fijo_df, first_renewal_day)

    buffer = io.BytesIO()
    with pd.ExcelWriter(buffer, engine="xlsxwriter") as writer:
        revision.to_excel(writer, index=False, sheet_name="Revision")
    buffer.seek(0)
    return buffer, revision, avisos


# ---------------------------------------------------------------------------
# 2. Recargas del día (sí y no)
# ---------------------------------------------------------------------------

def _recargas_dia(data, dia_fijo_df, fecha):
    """Devuelve (renewals_actualizado, next_renewals_actualizado, salida)."""
    fecha = pd.Timestamp(fecha).normalize()
    mapas = _mapas_estado(data)
    next_renewals = _limpiar_hoja(data["next_renewals"])
    renewals = _limpiar_hoja(data["renewals"])

    # Paso 1: quitar canceladas de Next Renewals (igual que antes).
    nr_m, nr_i = _norm(_col(next_renewals, "msisdn")), _norm(_col(next_renewals, "iccid"))
    cancelada = pd.Series([_estado(mapas, m, i)["cancelada"] for m, i in zip(nr_m, nr_i)],
                          index=next_renewals.index, dtype=bool)
    canceladas_nr = next_renewals[cancelada]
    next_renewals = next_renewals[~cancelada]

    # Paso 2: las de hoy pasan a Renewals y salen de Next Renewals.
    es_hoy = _a_fecha(_col(next_renewals, "fechaRenovacionServicio")) == fecha
    recargas_hoy = next_renewals[es_hoy].copy()
    renewals_actualizado = pd.concat([renewals, recargas_hoy], ignore_index=True).drop_duplicates()
    next_renewals_actualizado = next_renewals[~es_hoy]

    # Paso 3: líneas que NO se recargan ese día.
    no = []
    # a) Canceladas con recarga programada ese día en Next Renewals.
    fechas_canc = _a_fecha(_col(canceladas_nr, "fechaRenovacionServicio"))
    for r, f in zip(canceladas_nr.itertuples(index=False), fechas_canc):
        if f == fecha:
            no.append({"icc_id": getattr(r, "iccid", ""), "msisdn": getattr(r, "msisdn", ""),
                       "motivo": "Cancelada"})
    # b) Canceladas cuyo día fijo es ese día (cada mes).
    lineas, _ = _leer_dias(dia_fijo_df)
    info = _info_lineas(data)
    for l in lineas:
        if l["dia"] != fecha.day:
            continue
        est = _estado(mapas, l["msisdn"], l["iccid"])
        if est["cancelada"] and est["fechaCancelacion"] <= fecha:
            datos = _buscar_info(info, l["msisdn"], l["iccid"]) or {}
            no.append({"icc_id": datos.get("iccid_raw", l["iccid"]),
                       "msisdn": datos.get("msisdn_raw", l["msisdn"]), "motivo": "Cancelada"})
    # c) No procede de ese día (salvo reactivadas).
    np_df = _limpiar_hoja(data["no_procede_base"])
    if not np_df.empty:
        np_df = np_df[_a_fecha(_col(np_df, "fechaRenovacionServicio")) == fecha]
        for r, m, i in zip(np_df.itertuples(index=False), _norm(_col(np_df, "msisdn")), _norm(_col(np_df, "iccid"))):
            if _estado(mapas, m, i)["no_procede"]:
                no.append({"icc_id": getattr(r, "iccid", ""), "msisdn": getattr(r, "msisdn", ""),
                           "motivo": "No procede"})

    si = pd.DataFrame({
        "icc_id": _col(recargas_hoy, "iccid").values,
        "msisdn": _col(recargas_hoy, "msisdn").values,
        "recargar": "SI",
        "motivo": "",
    })
    no = pd.DataFrame(no, columns=["icc_id", "msisdn", "motivo"])
    no["recargar"] = "NO"
    if not no.empty:
        no["_ms"] = _norm(no["msisdn"])
        no = no.drop_duplicates("_ms", keep="first")  # "Cancelada" va primero
        no = no[~no["_ms"].isin(set(_norm(si["msisdn"])))].drop(columns="_ms")

    salida = pd.concat([si, no[["icc_id", "msisdn", "recargar", "motivo"]]], ignore_index=True)

    # --- recarga extra (igual que antes) ---
    extra = _limpiar_hoja(data["recarga_extra"])
    if not extra.empty and "msisdn" in extra.columns and "bump" in extra.columns:
        extra = extra.dropna(subset=["msisdn"]).copy()
        extra["_ms"] = _norm(extra["msisdn"])
        extra = extra.drop_duplicates("_ms", keep="last")
        salida["_ms"] = _norm(salida["msisdn"])
        salida = salida.merge(extra[["_ms", "bump"]], on="_ms", how="left").drop(columns="_ms")
    else:
        salida["bump"] = None
    salida = salida[["icc_id", "msisdn", "bump", "recargar", "motivo"]]
    return renewals_actualizado, next_renewals_actualizado, salida


def procesar_recargas_dia_fijo(fecha):
    """Igual que "Procesar recargas" del flujo original, más las que NO van.

    Escribe Renewals y Next Renewals (como antes).
    """
    data = cargar_base_operativa()
    spreadsheet = data["spreadsheet"]
    dia_fijo_df = cargar_dia_fijo(spreadsheet)
    renewals_act, next_act, salida = _recargas_dia(data, dia_fijo_df, fecha)
    guardar_df("Renewals", renewals_act, spreadsheet)
    guardar_df("Next Renewals", next_act, spreadsheet)
    nombre_archivo = f"Recargas_diarias_{pd.Timestamp(fecha).date()}.xlsx"
    return nombre_archivo, salida, convertir_a_excel(salida)


# ---------------------------------------------------------------------------
# 3. Consulta
# ---------------------------------------------------------------------------

def consultar_dia_fijo(identificador):
    ident = _norm_valor(identificador)
    if not ident:
        return None
    data = cargar_base_operativa()
    dia_fijo_df = cargar_dia_fijo(data["spreadsheet"])
    lineas, _ = _leer_dias(dia_fijo_df)
    linea = next((l for l in lineas if ident in (l["msisdn"], l["iccid"])), None)
    datos = _buscar_info(_info_lineas(data), ident, ident)
    if linea is None and not datos:
        return None
    m = linea["msisdn"] if linea else _norm_valor((datos or {}).get("msisdn_raw", ""))
    i = linea["iccid"] if linea else _norm_valor((datos or {}).get("iccid_raw", ""))
    est = _estado(_mapas_estado(data), m, i)
    estado = "Cancelada" if est["cancelada"] else "No procede" if est["no_procede"] else "Activa"
    datos = datos or {}
    return {
        "nombre": datos.get("nombre", ""),
        "msisdn": m,
        "iccid": i,
        "codigoDistribuidora": datos.get("codigoDistribuidora", ""),
        "diaRecarga": f"{linea['dia']} de cada mes" if linea else "NO está en DiaFijo",
        "ultimaFecha (Activations/Renewals/Si procede)": _fecha_txt(datos.get("ultimaFecha")),
        "ultimaRenewal": _fecha_txt(est["ultimaRenewal"]),
        "ultimaCancelacion": _fecha_txt(est["fechaCancelacion"]),
        "ultimoNoProcede": _fecha_txt(est["fechaNoProcede"]),
        "estado": estado,
    }
