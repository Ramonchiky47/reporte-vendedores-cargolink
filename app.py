#!/usr/bin/env python3
"""App con login y un botón para generar el Reporte de Vendedores de CargoLink.

Backend de datos: Postgres (Supabase), vía DATABASE_URL. Pensada para correr
tanto local como en una plataforma serverless (Vercel): no depende de disco
persistente ni de subprocesos — la descarga de CargoLink corre inline y los
resultados se guardan directo en la base de datos.
"""

import base64
import calendar
import csv
import difflib
import hashlib
import inspect
import hmac
import io
import itertools
import json
import mimetypes
import os
import random
import collections
import re
import statistics
import threading
import secrets
import smtplib
import time
from email.message import EmailMessage
from datetime import date, datetime, timedelta
from functools import wraps
from zoneinfo import ZoneInfo

import openpyxl
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
import psycopg
import requests
from bs4 import BeautifulSoup
from dotenv import load_dotenv
from flask import Flask, flash, g, jsonify, redirect, render_template, render_template_string, request, send_file, session, url_for
from flask_wtf import CSRFProtect
from markupsafe import Markup, escape
from psycopg.rows import dict_row
from werkzeug.utils import secure_filename
from xhtml2pdf import pisa

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(BASE_DIR, ".env"))

DATABASE_URL = (os.environ.get("DATABASE_URL") or "").strip()
TZ_LOCAL = ZoneInfo(os.environ.get("TZ_LOCAL", "America/Mexico_City"))
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def fecha_valida_o_vacia(texto):
    """Regresa `texto` si es una fecha YYYY-MM-DD real (no solo con el formato
    correcto: rechaza cosas como "2026-99-99"), o "" si no. Para sanear
    parámetros de filtro que vienen de la URL antes de mandarlos a SQL."""
    texto = (texto or "").strip()
    if not DATE_RE.match(texto):
        return ""
    try:
        datetime.strptime(texto, "%Y-%m-%d")
    except ValueError:
        return ""
    return texto

CARGOLINK_LOGIN_URL = "https://fwd.cargolink.mx/seguridad/control.php?loginfrom=usuario"
CARGOLINK_REPORT_URL = "https://fwd.cargolink.mx/templates/pdfs/excel_vendedores.php"

ANTIGUEDAD_BUCKET_LABELS = {
    "porvencer": "Por vencer", "0a30": "0-30", "31a60": "31-60", "61a90": "61-90",
    "91a120": "91-120", "121a150": "121-150", "151a180": "151-180", "mas181": "+181",
}
ANTIGUEDAD_EGRESOS_BUCKETS = ["por_vencer", "dias_0_7", "dias_8_14", "dias_15_21", "dias_22_28", "dias_29_35", "mas_36"]
ANTIGUEDAD_EGRESOS_BUCKET_LABELS = {
    "por_vencer": "Por vencer", "dias_0_7": "0-7", "dias_8_14": "8-14", "dias_15_21": "15-21",
    "dias_22_28": "22-28", "dias_29_35": "29-35", "mas_36": "+36",
}
CARGOLINK_ANTIGUEDAD_EGRESOS_URL = "https://fwd.cargolink.mx/templates/antiguedadSaldoEgreso/"
CARGOLINK_REPORTE_CLIENTES_URL = "https://fwd.cargolink.mx/templates/pdfs/ReporteClientesExcel.php"
CARGOLINK_LIQ_VENDEDOR_URL = "https://fwd.cargolink.mx/templates/egresos_liq_vendedor/"
CARGOLINK_PAGOS_URL = "https://fwd.cargolink.mx/templates/reportePagos/"
RECIBO_PAGO_VENTANA_DIAS = 6  # (legado)  +/- días alrededor de la fecha leída del recibo, para buscar el movimiento bancario en CargoLink


def get_secret_key():
    env_key = (os.environ.get("SECRET_KEY") or "").strip()
    if env_key:
        return env_key
    # Sin SECRET_KEY fija, las sesiones no sobreviven un reinicio del proceso
    # (normal en serverless). Sirve para correr rápido en local sin configurar nada.
    return secrets.token_hex(32)


# Reserva de conexiones abiertas (por proceso). Abrir una conexión nueva a
# Supabase cuesta ~0.3-0.5 s (TCP + TLS + autenticación en el pooler), y cada
# página abría 3-6 (permisos, notificaciones, la ruta...). Ahora "cerrar" una
# conexión hace rollback (lo mismo que descarta un cierre real) y la deja en
# reserva para la siguiente llamada; dos get_db() simultáneos siguen
# recibiendo conexiones distintas, así que las transacciones no se mezclan.
_RESERVA_CONEXIONES = []
_RESERVA_CANDADO = threading.Lock()
_RESERVA_MAX = 4
_RESERVA_EDAD_MAX_S = 120  # no reutilizar conexiones inactivas por más tiempo


class _ConexionReutilizable:
    """Envuelve una conexión de psycopg; close() la regresa a la reserva."""

    def __init__(self, conn):
        self._conn = conn
        self._cerrada = False

    def close(self):
        if self._cerrada:
            return
        self._cerrada = True
        conn = self._conn
        try:
            if conn.closed or conn.broken:
                return
            conn.rollback()
            if conn.info.transaction_status != psycopg.pq.TransactionStatus.IDLE:
                conn.close()
                return
        except Exception:
            try:
                conn.close()
            except Exception:
                pass
            return
        with _RESERVA_CANDADO:
            if len(_RESERVA_CONEXIONES) < _RESERVA_MAX:
                _RESERVA_CONEXIONES.append((time.monotonic(), conn))
                return
        conn.close()

    def __getattr__(self, nombre):
        return getattr(self._conn, nombre)

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass


def get_db():
    if not DATABASE_URL:
        raise RuntimeError("Falta la variable de entorno DATABASE_URL.")
    ahora = time.monotonic()
    while True:
        with _RESERVA_CANDADO:
            entrada = _RESERVA_CONEXIONES.pop() if _RESERVA_CONEXIONES else None
        if entrada is None:
            break
        usada_en, conn = entrada
        if ahora - usada_en > _RESERVA_EDAD_MAX_S or conn.closed or conn.broken:
            try:
                conn.close()
            except Exception:
                pass
            continue
        return _ConexionReutilizable(conn)
    # prepare_threshold=None: el pooler de Supabase (modo transacción) no
    # soporta sentencias preparadas del lado del servidor, y con conexiones
    # reutilizadas psycopg las activaría tras 5 usos de la misma consulta.
    return _ConexionReutilizable(psycopg.connect(DATABASE_URL, row_factory=dict_row, prepare_threshold=None))


_cache_consultas = {}


def consulta_cacheada(clave, ttl_segundos, fn):
    """Memoriza en proceso (sin persistencia) el resultado de `fn` por
    `ttl_segundos`. Pensado para consultas que no dependen del periodo
    pedido (catálogos, historial completo) y que si no se repiten muchas
    veces por página (p. ej. la tendencia de 6 meses de Resultados llama a
    construir_inicio_crm una vez por mes) — evita re-pegarle a la misma
    tabla completa una y otra vez en la misma carga de página."""
    ahora = time.monotonic()
    entrada = _cache_consultas.get(clave)
    if entrada is not None and ahora - entrada[0] < ttl_segundos:
        return entrada[1]
    valor = fn()
    _cache_consultas[clave] = (ahora, valor)
    return valor


def consulta_sql_cacheada(clave, ttl_segundos, sql, params=None, db=None):
    """consulta_cacheada() para el caso común de una sola consulta SQL. Si
    se pasa una conexión `db` ya abierta, la reutiliza en cache-miss (no la
    cierra — es responsabilidad de quien la abrió); si no, abre y cierra
    una propia. Reutilizar la conexión del llamador importa: contra un
    Postgres remoto (Supabase) el costo dominante es abrir la conexión, no
    ejecutar la consulta — abrir una nueva por cada tabla, en vez de una
    sola para varias, puede ser más lento que ni cachear."""
    def ejecutar():
        if db is not None:
            return db.execute(sql, params or ()).fetchall()
        conexion = get_db()
        try:
            return conexion.execute(sql, params or ()).fetchall()
        finally:
            conexion.close()
    return consulta_cacheada(clave, ttl_segundos, ejecutar)


def init_db():
    """Crea las tablas si no existen (primer arranque en una base vacía).

    El login usa el catálogo de accesos de Seguimiento de Importaciones
    (auth.users + public.app_user_permissions, mismo proyecto Supabase) en
    vez de una tabla de usuarios propia."""
    db = get_db()
    # app_user_permissions la crea Seguimiento de Importaciones, no esta app;
    # solo se le agrega esta columna (aditivo, no rompe su propio código) para
    # el nuevo permiso de Autorizador de Minutas (CRM → Tareas).
    db.execute("ALTER TABLE public.app_user_permissions ADD COLUMN IF NOT EXISTS puede_autorizar_minutas boolean not null default false;")
    # Tareas sin autorización: las tareas que crea este usuario cuentan de
    # inmediato (se guardan ya autorizadas), sin pasar por el Autorizador.
    db.execute("ALTER TABLE public.app_user_permissions ADD COLUMN IF NOT EXISTS tareas_sin_autorizacion boolean not null default false;")
    # Ver seguimientos de todos: gerentes/dirección que deben ver los
    # Seguimientos (CRM → Seguimientos) de todos los usuarios.
    db.execute("ALTER TABLE public.app_user_permissions ADD COLUMN IF NOT EXISTS ver_seguimientos_todos boolean not null default false;")
    # Ver seguimientos de su plaza: líderes de plaza (ven los Seguimientos
    # de los vendedores de sus plazas permitidas).
    db.execute("ALTER TABLE public.app_user_permissions ADD COLUMN IF NOT EXISTS ver_seguimientos_plaza boolean not null default false;")
    # Operativo(s) que reciben por default las solicitudes de Transporte
    # Nacional (catalogo_operativos lo administra otra pantalla/app).
    db.execute("ALTER TABLE IF EXISTS catalogo_operativos ADD COLUMN IF NOT EXISTS default_transporte_nacional boolean not null default false;")
    # Historial de cambios de bookings entre actualizaciones (ver
    # registrar_cambios_bookings): eliminado / nuevo / monto / vendedor.
    db.execute("""
        CREATE TABLE IF NOT EXISTS reporte_bookings_cambios (
            id bigint generated always as identity primary key,
            detectado_en timestamptz not null default now(),
            referencia text not null,
            tipo text not null,
            vendedor_antes text, vendedor_despues text,
            profit_antes numeric, profit_despues numeric,
            venta_antes numeric, venta_despues numeric,
            cliente text, fecha_booking timestamptz
        );
    """)
    db.execute("CREATE INDEX IF NOT EXISTS idx_reporte_bookings_cambios_fecha ON reporte_bookings_cambios (detectado_en);")
    # Transporte Terrestre Internacional: aviso de "nueva" para Pricing y
    # archivos adjuntos (vendedor al solicitar / Pricing al responder), igual
    # que Transporte Nacional. Las solicitudes que ya estaban contestadas se
    # dan por vistas para que solo se marquen las pendientes.
    db.execute("ALTER TABLE IF EXISTS crm_solicitudes_transporte_terrestre ADD COLUMN IF NOT EXISTS visto_por_pricing_en timestamptz;")
    # Estados nuevos de Terrestre Internacional (ver ESTADOS_SOLICITUD_TRANSPORTE_TERRESTRE).
    db.execute("ALTER TABLE IF EXISTS crm_solicitudes_transporte_terrestre ALTER COLUMN estado SET DEFAULT 'Por Cotizar';")
    db.execute("""
        UPDATE crm_solicitudes_transporte_terrestre SET estado = CASE estado
            WHEN 'Solicitud' THEN CASE WHEN visto_por_pricing_en IS NULL THEN 'Por Cotizar' ELSE 'Cotización en curso' END
            WHEN 'En proceso' THEN 'Cotización en curso'
            WHEN 'Cotizado' THEN 'Cotizada'
            ELSE estado END
        WHERE estado IN ('Solicitud', 'En proceso', 'Cotizado');
    """)
    db.execute("""
        UPDATE crm_solicitudes_transporte_terrestre SET visto_por_pricing_en = coalesce(respondido_en, now())
        WHERE visto_por_pricing_en IS NULL AND estado NOT IN ('Solicitud', 'En proceso', 'Por Cotizar', 'Cotización en curso');
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS crm_solicitudes_transporte_terrestre_archivos (
            id bigint generated always as identity primary key,
            solicitud_id bigint references crm_solicitudes_transporte_terrestre(id) on delete cascade,
            nombre_archivo text not null,
            tipo_mime text not null,
            contenido bytea not null,
            subido_por text,
            origen text,
            creado_en timestamptz not null default now()
        );
    """)
    # Mismo patrón, para el permiso de Administración (antigüedad de saldos /
    # correos de cobranza), antes exclusivo de es_admin.
    db.execute("ALTER TABLE public.app_user_permissions ADD COLUMN IF NOT EXISTS puede_ver_administracion boolean not null default false;")
    # Permiso aparte para el reporte de Antigüedad de Saldos (Egresos) —
    # antes solo lo daba puede_ver_administracion; ahora se puede otorgar
    # solo, sin dar el resto de Administración.
    db.execute("ALTER TABLE public.app_user_permissions ADD COLUMN IF NOT EXISTS puede_ver_antiguedad_saldos boolean not null default false;")
    # "Solo ver su información" (Catálogos → Visualización de Plazas): ata
    # el login a UN vendedor del catálogo y, si está marcado, restringe a
    # ese usuario a los datos de ese vendedor únicamente (además de sus
    # plazas permitidas) en CRM, Ventas/Dashboard, Venta diaria y Reportes.
    db.execute("ALTER TABLE public.app_user_permissions ADD COLUMN IF NOT EXISTS vendedor_asociado text;")
    db.execute("ALTER TABLE public.app_user_permissions ADD COLUMN IF NOT EXISTS solo_su_informacion boolean not null default false;")
    # Excepción puntual: el correo (auth.users.email) de una persona más
    # cuyas cotizaciones CREADAS POR ELLA también se le reflejan a este
    # usuario — SOLO en CRM → Cotizaciones, no en Booking/Clientes/
    # Dashboard/Reportes. No es necesariamente un vendedor del catálogo
    # (puede ser cualquier login con acceso a CRM). Caso real: las
    # cotizaciones que crea Fatima Lopez también deben verse reflejadas a
    # Armando Villanueva Silva.
    db.execute("ALTER TABLE public.app_user_permissions ADD COLUMN IF NOT EXISTS cotizaciones_creador_extra text;")
    # "Solo ver sus cuentas" (Catálogos → Visualización de Plazas): análogo a
    # "Solo ver su información" pero para el rol de Desarrollador/Customer —
    # ata el login a UN desarrollador del catálogo y, si está marcado,
    # restringe a ese usuario a las cuentas (asignacion_de_clientes.
    # desarrollador) de ese desarrollador únicamente, en CRM → Clientes,
    # Contactos, Grupos y Cotizaciones (no en Dashboard/Venta diaria/
    # Reportes/Booking, que son vistas de desempeño de vendedor, no de
    # cuentas). Independiente de vendedor_asociado/solo_su_informacion.
    db.execute("ALTER TABLE public.app_user_permissions ADD COLUMN IF NOT EXISTS desarrollador_asociado text;")
    db.execute("ALTER TABLE public.app_user_permissions ADD COLUMN IF NOT EXISTS solo_su_informacion_desarrollador boolean not null default false;")
    # "Solo ver las que crea" (Catálogos → Visualización de Plazas): otra
    # restricción independiente, solo para CRM → Cotizaciones — no requiere
    # asociar nada de un catálogo, compara directamente contra el user_id de
    # la sesión (crm_cotizaciones.creado_por_user_id). Se puede combinar con
    # vendedor_asociado y/o desarrollador_asociado (todas aplican a la vez).
    db.execute("ALTER TABLE public.app_user_permissions ADD COLUMN IF NOT EXISTS cotizaciones_solo_propias boolean not null default false;")
    # "Tipo de usuario" (Catálogos → Visibilidad de Plazas): solo para
    # mostrar/precargar el tipo elegido en el formulario — la restricción
    # real la siguen dando los campos de arriba (solo_su_informacion,
    # vendedor_asociado, etc.) y las dos tablas de abajo, nunca esta
    # columna directamente.
    db.execute("ALTER TABLE public.app_user_permissions ADD COLUMN IF NOT EXISTS tipo_usuario text;")
    # Listas de vendedores/desarrolladores permitidos (plural, a diferencia
    # de vendedor_asociado/desarrollador_asociado que son UNO solo): para
    # roles como "Team Leader de Desarrolladores" (ve sus cuentas + las de
    # un grupo puntual de otros desarrolladores, sin importar su plaza) o
    # "Sales Support" (ve las cuentas de varios vendedores/desarrolladores
    # concretos). A diferencia de plazas_permitidas (obligatoria para
    # todos), estas dos son opt-in: cero filas = sin restricción por este
    # mecanismo (no "ve nada"), para no afectar a nadie que ya existía
    # antes de este cambio.
    db.execute("""
        CREATE TABLE IF NOT EXISTS app_user_vendedores_permitidos (
            user_id uuid not null,
            vendedor text not null,
            primary key (user_id, vendedor)
        );
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS app_user_desarrolladores_permitidos (
            user_id uuid not null,
            desarrollador text not null,
            primary key (user_id, desarrollador)
        );
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS catalogo_vendedores (
            id bigint generated always as identity primary key,
            vendedor text not null unique,
            plaza text not null,
            ocultar_detalle boolean not null default false
        );
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS catalogo_desarrolladores (
            id bigint generated always as identity primary key,
            desarrollador text not null unique,
            plaza text not null
        );
    """)
    # Otros nombres con que CargoLink identifica a la misma persona (p.ej.
    # "Silvana Abigail" en bookings/presupuesto vs "Silvana Rios" en la
    # asignación de clientes), separados por coma.
    db.execute("ALTER TABLE catalogo_desarrolladores ADD COLUMN IF NOT EXISTS otros_nombres text")
    db.execute("""
        CREATE TABLE IF NOT EXISTS catalogo_presupuesto (
            id bigint generated always as identity primary key,
            mes text not null,
            vendedor text,
            desarrollador text,
            presupuesto numeric not null,
            CONSTRAINT chk_catalogo_presupuesto_vendedor_o_desarrollador
                CHECK (vendedor IS NOT NULL OR desarrollador IS NOT NULL)
        );
    """)
    db.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS uq_catalogo_presupuesto_mes_vendedor_dev
            ON catalogo_presupuesto (mes, coalesce(vendedor, ''), coalesce(desarrollador, ''));
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS antiguedad_saldos_envio_clientes (
            id_cliente text primary key,
            cliente text not null,
            activo boolean not null default true,
            actualizado_en timestamptz not null default now()
        );
    """)
    # Estado de cuenta (Administración): contacto de cobranza que se imprime al
    # pie, y referencia de cliente / contenedores por booking (se consultan una
    # vez en CargoLink y se reusan).
    db.execute("""
        CREATE TABLE IF NOT EXISTS estado_cuenta_contacto (
            id integer primary key default 1,
            nombre text, puesto text, telefono text, correo text,
            actualizado_en timestamptz not null default now()
        );
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS estado_cuenta_bookings (
            no_booking text primary key,
            referencia text, contenedores text,
            actualizado_en timestamptz not null default now()
        );
    """)
    db.execute("ALTER TABLE estado_cuenta_bookings ADD COLUMN IF NOT EXISTS atd text;")
    db.execute("ALTER TABLE estado_cuenta_bookings ADD COLUMN IF NOT EXISTS eta text;")
    # completo = ya se consultaron también ATD/ETA (las filas viejas se vuelven a consultar una vez).
    db.execute("ALTER TABLE estado_cuenta_bookings ADD COLUMN IF NOT EXISTS completo boolean not null default false;")
    db.execute("""
        CREATE TABLE IF NOT EXISTS antiguedad_saldos_copia_correos (
            id bigint generated always as identity primary key,
            correo text not null unique,
            creado_en timestamptz not null default now()
        );
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS catalogo_clientes_por_pagar (
            id bigint generated always as identity primary key,
            id_cliente text not null unique,
            nombre text not null,
            correo text,
            telefono text
        );
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS recibos_pago_procesados (
            id bigint generated always as identity primary key,
            nombre_archivo text not null,
            contenido_archivo bytea not null,
            tipo_mime text not null,
            monto_extraido numeric,
            moneda_extraida text,
            proveedor_extraido text,
            fecha_extraida date,
            candidatos_proveedor jsonb,
            candidatos_pago jsonb,
            id_proveedor_elegido text,
            id_pago_elegido text,
            estatus text not null default 'pendiente',
            mensaje text,
            creado_por_user_id uuid,
            creado_en timestamptz not null default now(),
            procesado_en timestamptz
        );
    """)
    db.execute("ALTER TABLE recibos_pago_procesados ADD COLUMN IF NOT EXISTS rfc_extraido text")
    db.execute("ALTER TABLE recibos_pago_procesados ADD COLUMN IF NOT EXISTS referencia_extraida text")
    db.execute("ALTER TABLE recibos_pago_procesados ADD COLUMN IF NOT EXISTS revisado_en timestamptz")
    db.execute("ALTER TABLE recibos_pago_procesados ADD COLUMN IF NOT EXISTS origen_coincidencia text")
    db.execute("ALTER TABLE recibos_pago_procesados ADD COLUMN IF NOT EXISTS proveedor_manual boolean NOT NULL DEFAULT false")
    db.execute("ALTER TABLE recibos_pago_procesados ADD COLUMN IF NOT EXISTS monto_verificado boolean")
    # Huella del archivo para no permitir subir dos veces el mismo recibo
    # (aunque lo renombren).
    db.execute("ALTER TABLE recibos_pago_procesados ADD COLUMN IF NOT EXISTS hash_archivo text")
    db.execute("UPDATE recibos_pago_procesados SET hash_archivo = encode(sha256(contenido_archivo), 'hex') WHERE hash_archivo IS NULL")
    db.execute("CREATE INDEX IF NOT EXISTS recibos_pago_hash_idx ON recibos_pago_procesados (hash_archivo)")
    db.execute("""
        CREATE TABLE IF NOT EXISTS antiguedad_saldos_egresos (
            id bigint generated always as identity primary key,
            proveedor text not null,
            id_proveedor text,
            moneda text not null,
            cliente text,
            factura_cliente text,
            estatus text,
            monto_cobrar numeric not null default 0,
            fecha_recepcion timestamp,
            referencia_booking text,
            fecha_factura date,
            factura text,
            vencimiento date,
            profit numeric,
            monto_factura numeric,
            folio_anticipo text,
            fecha_anticipo date,
            monto_anticipo_aplicado numeric,
            por_vencer numeric not null default 0,
            dias_0_7 numeric not null default 0,
            dias_8_14 numeric not null default 0,
            dias_15_21 numeric not null default 0,
            dias_22_28 numeric not null default 0,
            dias_29_35 numeric not null default 0,
            mas_36 numeric not null default 0,
            total numeric not null default 0,
            generado_en timestamptz not null default now()
        );
    """)
    db.execute("ALTER TABLE antiguedad_saldos_egresos ADD COLUMN IF NOT EXISTS monto_cobrar numeric not null default 0;")
    db.execute("ALTER TABLE antiguedad_saldos_egresos ADD COLUMN IF NOT EXISTS id_proveedor text;")
    db.execute("""
        CREATE TABLE IF NOT EXISTS antiguedad_saldos_ingresos (
            id bigint generated always as identity primary key,
            cliente text,
            booking text,
            folio text,
            fecha_factura text,
            vencimiento text,
            dias_vencimiento numeric,
            moneda text,
            total numeric not null default 0,
            generado_en timestamptz not null default now()
        );
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS reporte_bookings (
            id bigint generated always as identity primary key,
            mes text not null,
            vendedor text not null,
            referencia text,
            fecha timestamptz,
            ejecutivo text,
            venta_por text,
            cliente_servicio text,
            venta numeric not null default 0,
            profit numeric not null default 0,
            margen numeric not null default 0
        );
    """)
    db.execute("CREATE INDEX IF NOT EXISTS idx_reporte_bookings_mes_vendedor ON reporte_bookings (mes, vendedor);")
    db.execute("""
        CREATE TABLE IF NOT EXISTS reporte_generaciones (
            id bigint generated always as identity primary key,
            fecha_inicio date not null,
            fecha_fin date not null,
            generado_en timestamptz not null default now()
        );
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS asignacion_de_clientes (
            id bigint generated always as identity primary key,
            folio integer,
            razon_social text not null,
            vendedor text,
            desarrollador text,
            tipo_cliente text,
            fecha_creacion timestamptz not null default now(),
            cant_booking integer not null default 0,
            fecha_ultimo_booking timestamptz
        );
    """)
    db.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS uq_asignacion_de_clientes_folio
            ON asignacion_de_clientes (folio);
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS usuario_plazas (
            id bigint generated always as identity primary key,
            usuario_id bigint not null references usuarios(id) on delete cascade,
            plaza text not null,
            unique (usuario_id, plaza)
        );
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS registro_ingresos (
            id bigint generated always as identity primary key,
            usuario_id bigint references usuarios(id) on delete set null,
            usuario text not null,
            fecha_hora timestamptz not null default now()
        );
    """)
    db.execute("CREATE INDEX IF NOT EXISTS idx_registro_ingresos_fecha ON registro_ingresos (fecha_hora desc);")
    # usuario_id venía de la tabla vieja "usuarios" (bigint), pero el login
    # ahora usa auth.users (UUID): cada INSERT fallaba y la Actividad de
    # Usuarios dejó de registrarse. Se pasa a texto una sola vez.
    db.execute("""
        DO $$
        BEGIN
            IF (SELECT data_type FROM information_schema.columns
                WHERE table_name = 'registro_ingresos' AND column_name = 'usuario_id') = 'bigint' THEN
                ALTER TABLE registro_ingresos DROP CONSTRAINT IF EXISTS registro_ingresos_usuario_id_fkey;
                ALTER TABLE registro_ingresos ALTER COLUMN usuario_id TYPE text USING usuario_id::text;
            END IF;
        END $$;
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS intentos_login (
            id bigint generated always as identity primary key,
            email text not null,
            exitoso boolean not null,
            creado_en timestamptz not null default now()
        );
    """)
    db.execute("CREATE INDEX IF NOT EXISTS idx_intentos_login_email_fecha ON intentos_login (lower(email), creado_en desc);")
    db.execute("""
        CREATE TABLE IF NOT EXISTS comisiones_liquidacion_detalle (
            id bigint generated always as identity primary key,
            folio integer not null,
            descripcion text not null,
            booking text not null,
            folio_cobro text,
            profit numeric not null default 0,
            vendedor text,
            pct_vendedor numeric,
            total_vendedor numeric not null default 0,
            desarrollador text,
            pct_desarrollador numeric,
            total_desarrollador numeric not null default 0,
            cargado_en timestamptz not null default now()
        );
    """)
    db.execute("CREATE INDEX IF NOT EXISTS idx_comisiones_liq_folio ON comisiones_liquidacion_detalle (folio);")
    # Antes "+ Cargar folio" solo hacía DELETE + INSERT del folio, sin
    # ninguna protección contra dos solicitudes al mismo tiempo (p. ej. un
    # doble clic mientras se espera la respuesta lenta de CargoLink): las
    # dos alcanzaban a borrar antes de que ninguna insertara, y las dos
    # insertaban su propio detalle completo encima — el folio 60 quedó así
    # con sus 422 bookings duplicados (844 filas). Este índice único hace
    # que un (folio, booking, folio_cobro) repetido sea imposible a nivel
    # de base de datos; comisiones_cargar() ahora hace upsert en vez de
    # insert simple para aprovecharlo.
    db.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_comisiones_liq_folio_booking_cobro "
        "ON comisiones_liquidacion_detalle (folio, booking, folio_cobro);"
    )
    db.execute("""
        CREATE TABLE IF NOT EXISTS comisiones_cobros_detalle (
            id bigint generated always as identity primary key,
            folio integer not null,
            etiqueta text not null,
            folio_cobro text,
            folio_factura text,
            referencia text not null,
            uuid text,
            tipo_docto text,
            tipo_referencia text,
            cliente text,
            fecha_factura date,
            fecha_cobro date,
            dias_diferencia integer,
            fecha_timbre text,
            banco text,
            moneda text,
            subtotal numeric not null default 0,
            iva numeric not null default 0,
            descuento numeric not null default 0,
            retencion numeric not null default 0,
            total numeric not null default 0,
            cargado_en timestamptz not null default now()
        );
    """)
    db.execute("CREATE INDEX IF NOT EXISTS idx_comisiones_cobros_folio ON comisiones_cobros_detalle (folio);")
    db.execute("CREATE INDEX IF NOT EXISTS idx_comisiones_cobros_referencia ON comisiones_cobros_detalle (referencia);")
    db.execute("""
        CREATE TABLE IF NOT EXISTS crm_grupos (
            id bigint generated always as identity primary key,
            nombre text not null unique
        );
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS crm_contactos (
            id bigint generated always as identity primary key,
            nombre text not null,
            apellido text,
            telefono text,
            correo text,
            observaciones text,
            creado_en timestamptz not null default now()
        );
    """)
    # Clientes "fuera de catálogo": cuando el cliente real de un contacto
    # todavía no existe en asignacion_de_clientes (o no le toca verlo por
    # su plaza/"solo su información"), puede escribirlo libre en vez de
    # quedar forzado a elegir solo del catálogo filtrado. Igual que
    # crm_tareas.asistentes: JSON (lista de strings) guardado como texto.
    db.execute("ALTER TABLE crm_contactos ADD COLUMN IF NOT EXISTS clientes_libres text NOT NULL DEFAULT '[]';")
    db.execute("""
        CREATE TABLE IF NOT EXISTS crm_contacto_clientes (
            contacto_id bigint not null references crm_contactos(id) on delete cascade,
            cliente_folio integer not null references asignacion_de_clientes(folio) on delete cascade,
            primary key (contacto_id, cliente_folio)
        );
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS crm_contacto_grupos (
            contacto_id bigint not null references crm_contactos(id) on delete cascade,
            grupo_id bigint not null references crm_grupos(id) on delete cascade,
            primary key (contacto_id, grupo_id)
        );
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS crm_incoterms (
            id bigint generated always as identity primary key,
            nombre text not null unique
        );
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS crm_modalidades (
            id bigint generated always as identity primary key,
            nombre text not null unique
        );
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS crm_tipos_ingreso_egreso (
            id bigint generated always as identity primary key,
            nombre text not null,
            id_externo integer,
            concepto_ingles text,
            naturaleza text,
            producto text,
            porcentaje_iva numeric,
            porcentaje_ret numeric,
            bloqueado boolean not null default false
        );
    """)
    db.execute("ALTER TABLE crm_tipos_ingreso_egreso DROP CONSTRAINT IF EXISTS crm_tipos_ingreso_egreso_nombre_key;")
    db.execute("ALTER TABLE crm_tipos_ingreso_egreso ADD COLUMN IF NOT EXISTS id_externo integer;")
    db.execute("ALTER TABLE crm_tipos_ingreso_egreso ADD COLUMN IF NOT EXISTS concepto_ingles text;")
    db.execute("ALTER TABLE crm_tipos_ingreso_egreso ADD COLUMN IF NOT EXISTS naturaleza text;")
    db.execute("ALTER TABLE crm_tipos_ingreso_egreso ADD COLUMN IF NOT EXISTS producto text;")
    db.execute("ALTER TABLE crm_tipos_ingreso_egreso ADD COLUMN IF NOT EXISTS porcentaje_iva numeric;")
    db.execute("ALTER TABLE crm_tipos_ingreso_egreso ADD COLUMN IF NOT EXISTS porcentaje_ret numeric;")
    db.execute("ALTER TABLE crm_tipos_ingreso_egreso ADD COLUMN IF NOT EXISTS bloqueado boolean not null default false;")
    db.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_crm_tipos_ingreso_egreso_id_externo "
        "ON crm_tipos_ingreso_egreso (id_externo) WHERE id_externo IS NOT NULL;"
    )
    db.execute("""
        CREATE TABLE IF NOT EXISTS crm_cotizaciones (
            id bigint generated always as identity primary key,
            id_cotizacion text not null unique,
            nombre_cotizacion text,
            fecha_creacion date not null default current_date,
            fecha_vencimiento date,
            vencimiento_modo text not null default 'libre',
            cliente_folio integer references asignacion_de_clientes(folio) on delete set null,
            cliente_prospecto text,
            contacto_id bigint references crm_contactos(id) on delete set null,
            origen text,
            destino text,
            hazmat boolean not null default false,
            hazmat_clase text,
            hazmat_un_imo text,
            incoterm_id bigint references crm_incoterms(id) on delete set null,
            modalidad_id bigint references crm_modalidades(id) on delete set null,
            tipo_ingreso_egreso_id bigint references crm_tipos_ingreso_egreso(id) on delete set null,
            tipo_ingreso_egreso_texto text,
            estibable boolean not null default false,
            tiempo_traslado text,
            via text,
            seguro_mercancia boolean not null default false,
            profit_estimado numeric,
            tipo_cambio numeric,
            descripcion text,
            creado_en timestamptz not null default now()
        );
    """)
    tipo_id_cotizacion = db.execute("""
        SELECT data_type FROM information_schema.columns
        WHERE table_name = 'crm_cotizaciones' AND column_name = 'id_cotizacion'
    """).fetchone()
    if tipo_id_cotizacion and tipo_id_cotizacion["data_type"] != "text":
        # Migración única: el ID de cotización pasó de numérico (6 dígitos) a
        # texto con prefijo "COT-" (12 caracteres). Los folios ya generados
        # conservan su número, solo se les da el nuevo formato.
        db.execute(
            "ALTER TABLE crm_cotizaciones ALTER COLUMN id_cotizacion TYPE text "
            "USING ('COT-' || lpad(id_cotizacion::text, 8, '0'));"
        )
    db.execute("ALTER TABLE crm_cotizaciones ADD COLUMN IF NOT EXISTS cliente_folio integer references asignacion_de_clientes(folio) on delete set null;")
    db.execute("ALTER TABLE crm_cotizaciones ADD COLUMN IF NOT EXISTS cliente_prospecto text;")
    db.execute("ALTER TABLE crm_cotizaciones ADD COLUMN IF NOT EXISTS nombre_cotizacion text;")
    db.execute("ALTER TABLE crm_cotizaciones ADD COLUMN IF NOT EXISTS contacto_id bigint references crm_contactos(id) on delete set null;")
    db.execute("ALTER TABLE crm_cotizaciones ADD COLUMN IF NOT EXISTS tipo_ingreso_egreso_id bigint references crm_tipos_ingreso_egreso(id) on delete set null;")
    db.execute("ALTER TABLE crm_cotizaciones ADD COLUMN IF NOT EXISTS tipo_ingreso_egreso_texto text;")
    db.execute("ALTER TABLE crm_cotizaciones ADD COLUMN IF NOT EXISTS creado_por_user_id uuid;")
    db.execute("""
        CREATE TABLE IF NOT EXISTS crm_motivos_perdida (
            id bigint generated always as identity primary key,
            nombre text not null unique,
            creado_en timestamptz not null default now()
        );
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS crm_actividades (
            id bigint generated always as identity primary key,
            nombre text not null unique,
            meta_mensual integer not null default 0,
            creado_en timestamptz not null default now()
        );
    """)
    # Las dos actividades que ya usa el Scorecard de Resultados (Customer
    # Facing Visit / Virtual Meeting) se siembran una sola vez con su meta
    # actual; si el usuario luego edita la meta desde el catálogo, este
    # ON CONFLICT DO NOTHING no la vuelve a pisar en el siguiente arranque.
    db.execute("""
        INSERT INTO crm_actividades (nombre, meta_mensual) VALUES
            ('CUSTOMER FACING VISIT', 10),
            ('VIRTUAL MEETING', 20)
        ON CONFLICT (nombre) DO NOTHING;
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS crm_tareas (
            id bigint generated always as identity primary key,
            actividad_id bigint not null references crm_actividades(id) on delete restrict,
            vendedor text not null,
            fecha date not null default current_date,
            tipo_contacto text not null check (tipo_contacto in ('cliente', 'prospecto')),
            cliente_folio integer references asignacion_de_clientes(folio) on delete set null,
            prospecto_nombre text,
            asistentes text not null default '[]',
            asunto text,
            acuerdos text,
            responsables text,
            fecha_compromiso date,
            autorizada boolean not null default false,
            autorizado_por_user_id uuid,
            autorizado_en timestamptz,
            creado_por_user_id uuid,
            creado_en timestamptz not null default now()
        );
    """)
    db.execute("ALTER TABLE crm_tareas ADD COLUMN IF NOT EXISTS responsables text;")
    db.execute("ALTER TABLE crm_tareas ADD COLUMN IF NOT EXISTS fecha_compromiso date;")
    # Calls: persona a la que se llamó, teléfono y fecha de la próxima
    # llamada (el "Asunto / Observaciones" se guarda en asunto). Una llamada
    # no lleva Cliente/Prospecto, así que tipo_contacto puede ir vacío.
    db.execute("ALTER TABLE crm_tareas ADD COLUMN IF NOT EXISTS llamada_persona text;")
    db.execute("ALTER TABLE crm_tareas ADD COLUMN IF NOT EXISTS llamada_telefono varchar(50);")
    db.execute("ALTER TABLE crm_tareas ADD COLUMN IF NOT EXISTS fecha_proxima_llamada date;")
    db.execute("ALTER TABLE crm_tareas ALTER COLUMN tipo_contacto DROP NOT NULL;")
    # Seguimientos: cuándo se marcó como hecho el seguimiento (próxima
    # llamada o fecha de compromiso) y quién lo marcó.
    db.execute("ALTER TABLE crm_tareas ADD COLUMN IF NOT EXISTS seguimiento_hecho_en timestamptz;")
    db.execute("ALTER TABLE crm_tareas ADD COLUMN IF NOT EXISTS seguimiento_hecho_por_user_id uuid;")
    db.execute("ALTER TABLE crm_tareas ADD COLUMN IF NOT EXISTS autorizada boolean not null default false;")
    db.execute("ALTER TABLE crm_tareas ADD COLUMN IF NOT EXISTS autorizado_por_user_id uuid;")
    db.execute("ALTER TABLE crm_tareas ADD COLUMN IF NOT EXISTS autorizado_en timestamptz;")
    # "asistentes" pasó de ser un texto libre + una "compañía" suelta a una
    # lista de pares {nombre, compania} (JSON guardado como texto, igual
    # que serie_json en otras vistas) para poder capturar varios asistentes
    # de distintas compañías en una misma tarea. Migración de una sola vez:
    # solo se dispara mientras exista la columna vieja "compania" (todavía
    # sin datos reales en producción), para no volver a pisar "asistentes"
    # en cada arranque una vez que ya haya tareas capturadas.
    tiene_columna_compania_vieja = db.execute("""
        SELECT 1 FROM information_schema.columns
        WHERE table_name = 'crm_tareas' AND column_name = 'compania'
    """).fetchone()
    if tiene_columna_compania_vieja:
        db.execute("ALTER TABLE crm_tareas DROP COLUMN compania;")
        db.execute("ALTER TABLE crm_tareas DROP COLUMN IF EXISTS asistentes;")
        db.execute("ALTER TABLE crm_tareas ADD COLUMN IF NOT EXISTS asistentes text NOT NULL DEFAULT '[]';")
    # Estatus de una cotización: 'vigente' y 'perdida' se guardan en esta
    # columna (perdida es la única acción manual real); "vencido" se
    # calcula al vuelo comparando fecha_vencimiento con hoy, y "ganada" se
    # calcula según si tiene renglones en crm_cotizacion_bookings — nunca
    # se guarda "ganada" ni "vencido" aquí.
    db.execute("ALTER TABLE crm_cotizaciones ADD COLUMN IF NOT EXISTS estatus text not null default 'vigente';")
    db.execute("ALTER TABLE crm_cotizaciones ADD COLUMN IF NOT EXISTS motivo_perdida_id bigint references crm_motivos_perdida(id) on delete set null;")
    db.execute("ALTER TABLE crm_cotizaciones ADD COLUMN IF NOT EXISTS perdida_en timestamptz;")
    db.execute("ALTER TABLE crm_cotizaciones ADD COLUMN IF NOT EXISTS comentario_perdida text;")
    db.execute("ALTER TABLE crm_cotizaciones ADD COLUMN IF NOT EXISTS mostrar_columna_impuesto boolean not null default true;")
    db.execute("ALTER TABLE crm_cotizaciones ADD COLUMN IF NOT EXISTS mostrar_totales boolean not null default true;")
    db.execute("""
        CREATE TABLE IF NOT EXISTS crm_cotizacion_bookings (
            id bigint generated always as identity primary key,
            cotizacion_id bigint not null references crm_cotizaciones(id) on delete cascade,
            booking_referencia text not null unique,
            aplicado_en timestamptz not null default now()
        );
    """)
    db.execute("CREATE INDEX IF NOT EXISTS idx_crm_cotizacion_bookings_cotizacion ON crm_cotizacion_bookings (cotizacion_id);")
    db.execute("""
        CREATE TABLE IF NOT EXISTS crm_solicitudes_maritimo_aereo (
            id bigint generated always as identity primary key,
            referencia text not null unique,
            cotizacion_id bigint references crm_cotizaciones(id) on delete set null,
            creado_por text,
            importacion_exportacion text,
            incoterm_id bigint references crm_incoterms(id) on delete set null,
            tipo_embarque text,
            pais_origen text,
            pais_destino text,
            lugar_recoleccion text,
            puerto_carga text,
            puerto_descarga text,
            lugar_entrega text,
            naviera_aerolinea text,
            fcl_numero_tipo_contenedores text,
            fcl_dias_libres_requeridos integer,
            producto text,
            lcl_air_dimensiones text,
            estibable boolean,
            requiere_inbond_usa boolean,
            hazmat boolean not null default false,
            carga_reefer boolean,
            temperatura text,
            requerimientos_especiales text,
            agente_a_cotizar text,
            descripcion_material text,
            anexos_notas text,
            fecha_creacion date not null default current_date,
            estado text not null default 'Solicitud',
            propiedad text,
            creado_en timestamptz not null default now()
        );
    """)
    db.execute("CREATE INDEX IF NOT EXISTS idx_crm_solicitudes_maritimo_aereo_cotizacion ON crm_solicitudes_maritimo_aereo (cotizacion_id);")
    db.execute("""
        CREATE TABLE IF NOT EXISTS crm_solicitudes_transporte_nacional (
            id bigint generated always as identity primary key,
            referencia text not null unique,
            cotizacion_id bigint references crm_cotizaciones(id) on delete set null,
            creado_por text,
            direccion_origen text not null,
            cp_origen text not null,
            direccion_destino text not null,
            cp_destino text not null,
            tipo_servicio text,
            tipo_ftl text,
            unidad_dedicada text,
            medidas_lineales text,
            peso numeric,
            peligroso text,
            un text not null,
            requisito_adicional text,
            estado text not null default 'Solicitud',
            respuesta_transporte_nacional text,
            respondido_por text,
            respondido_en timestamptz,
            operativo_asignado_id bigint references catalogo_operativos(id) on delete set null,
            visto_por_vendedor_en timestamptz,
            creado_en timestamptz not null default now()
        );
    """)
    db.execute("CREATE INDEX IF NOT EXISTS idx_crm_solicitudes_transporte_nacional_cotizacion ON crm_solicitudes_transporte_nacional (cotizacion_id);")
    db.execute("""
        CREATE TABLE IF NOT EXISTS crm_solicitudes_transporte_nacional_respuestas (
            id bigint generated always as identity primary key,
            solicitud_id bigint references crm_solicitudes_transporte_nacional(id) on delete cascade,
            respuesta text,
            respondido_por text,
            creado_en timestamptz not null default now()
        );
    """)
    db.execute("ALTER TABLE public.app_user_permissions ADD COLUMN IF NOT EXISTS puede_transporte_nacional boolean not null default false;")
    # Datos internos que captura solo el operativo al contestar (no los ve
    # el vendedor ni salen en el PDF).
    db.execute("ALTER TABLE crm_solicitudes_transporte_nacional ADD COLUMN IF NOT EXISTS proveedor text;")
    db.execute("ALTER TABLE crm_solicitudes_transporte_nacional ADD COLUMN IF NOT EXISTS observaciones text;")
    # UN# solo es obligatorio cuando la carga es peligrosa.
    db.execute("ALTER TABLE crm_solicitudes_transporte_nacional ALTER COLUMN un DROP NOT NULL;")
    # Aviso de "nuevo" para Pricing: cuándo lo abrió por última vez el
    # operativo, y cuándo el vendedor la regresó con comentarios nuevos.
    db.execute("ALTER TABLE crm_solicitudes_transporte_nacional ADD COLUMN IF NOT EXISTS visto_por_pricing_en timestamptz;")
    db.execute("ALTER TABLE crm_solicitudes_transporte_nacional ADD COLUMN IF NOT EXISTS reenviado_en timestamptz;")
    db.execute("""
        CREATE TABLE IF NOT EXISTS crm_solicitudes_transporte_nacional_archivos (
            id bigint generated always as identity primary key,
            solicitud_id bigint references crm_solicitudes_transporte_nacional(id) on delete cascade,
            nombre_archivo text not null,
            tipo_mime text not null,
            contenido bytea not null,
            subido_por text,
            creado_en timestamptz not null default now()
        );
    """)
    # Origen del adjunto: 'vendedor' (al crear/editar la solicitud) o
    # 'pricing' (al responder). Los existentes se infieren por quién lo subió.
    db.execute("ALTER TABLE crm_solicitudes_transporte_nacional_archivos ADD COLUMN IF NOT EXISTS origen text;")
    db.execute("""
        UPDATE crm_solicitudes_transporte_nacional_archivos a
        SET origen = CASE
            WHEN EXISTS (SELECT 1 FROM crm_solicitudes_transporte_nacional_respuestas r
                         WHERE r.solicitud_id = a.solicitud_id AND r.creado_en = a.creado_en) THEN 'pricing'
            WHEN lower(coalesce(a.subido_por, '')) = lower(coalesce(s.creado_por, '')) THEN 'vendedor'
            ELSE 'pricing' END
        FROM crm_solicitudes_transporte_nacional s
        WHERE s.id = a.solicitud_id AND a.origen IS NULL;
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS crm_solicitudes_transporte_nacional_comentarios (
            id bigint generated always as identity primary key,
            solicitud_id bigint references crm_solicitudes_transporte_nacional(id) on delete cascade,
            comentario text not null,
            creado_por text,
            creado_en timestamptz not null default now()
        );
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS crm_firmas (
            user_id uuid primary key,
            nombre_firma text,
            puesto text,
            telefono text,
            correo text,
            updated_at timestamptz not null default now()
        );
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS crm_plazas_habilitadas (
            plaza text primary key,
            creado_en timestamptz not null default now()
        );
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS crm_cotizacion_productos (
            id bigint generated always as identity primary key,
            cotizacion_id bigint not null references crm_cotizaciones(id) on delete cascade,
            producto_id bigint references crm_tipos_ingreso_egreso(id) on delete set null,
            producto_texto text,
            cantidad numeric not null default 1,
            precio_unitario numeric not null default 0,
            moneda text not null default 'MXN',
            causa_impuesto boolean not null default false,
            impuesto numeric not null default 0,
            orden integer not null default 0
        );
    """)
    db.execute("ALTER TABLE crm_cotizacion_productos ADD COLUMN IF NOT EXISTS moneda text not null default 'MXN';")
    db.execute("ALTER TABLE crm_cotizacion_productos ADD COLUMN IF NOT EXISTS causa_impuesto boolean not null default false;")
    db.execute("ALTER TABLE crm_cotizacion_productos ADD COLUMN IF NOT EXISTS impuesto numeric not null default 0;")
    db.execute("ALTER TABLE crm_cotizacion_productos ADD COLUMN IF NOT EXISTS producto_texto text;")
    db.execute("ALTER TABLE crm_cotizacion_productos ADD COLUMN IF NOT EXISTS observaciones text;")
    db.execute("CREATE INDEX IF NOT EXISTS idx_crm_cotizacion_productos_cotizacion ON crm_cotizacion_productos (cotizacion_id);")
    db.execute("""
        INSERT INTO crm_incoterms (nombre) VALUES
            ('EXW'), ('FCA'), ('FAS'), ('FOB'), ('CFR'), ('CIF'), ('CPT'), ('CIP'), ('DAP'), ('DPU'), ('DDP')
        ON CONFLICT (nombre) DO NOTHING;
    """)
    db.execute("""
        INSERT INTO crm_modalidades (nombre) VALUES
            ('Aéreo'), ('Marítimo'), ('Terrestre'), ('Multimodal'), ('Paquetería')
        ON CONFLICT (nombre) DO NOTHING;
    """)
    db.commit()
    db.close()


def parse_presupuesto(raw):
    cleaned = (raw or "").replace(",", "").replace("$", "").replace(" ", "").strip()
    return float(cleaned)


MESES_ES = [
    "Enero", "Febrero", "Marzo", "Abril", "Mayo", "Junio",
    "Julio", "Agosto", "Septiembre", "Octubre", "Noviembre", "Diciembre",
]


def get_vendedores(db):
    filas = db.execute("SELECT vendedor FROM catalogo_vendedores ORDER BY vendedor").fetchall()
    return [f["vendedor"] for f in filas]


def get_desarrolladores(db):
    filas = db.execute("SELECT desarrollador FROM catalogo_desarrolladores ORDER BY desarrollador").fetchall()
    return [f["desarrollador"] for f in filas]


def opciones_mes():
    anio_actual = datetime.now(TZ_LOCAL).year
    opciones = []
    for anio in range(anio_actual - 1, anio_actual + 2):
        for mes_num, nombre in enumerate(MESES_ES, start=1):
            opciones.append({"value": f"{anio}-{mes_num:02d}", "label": f"{nombre} - {anio}"})
    return opciones


MESES_VALIDOS = {opt["value"] for opt in opciones_mes()}
PRESUPUESTO_COLUMNAS = ["mes", "vendedor", "desarrollador", "presupuesto"]


def leer_filas_csv(file_storage):
    stream = io.StringIO(file_storage.stream.read().decode("utf-8-sig"))
    reader = csv.DictReader(stream)
    return [{(k or "").strip().lower(): v for k, v in row.items()} for row in reader]


def leer_filas_xlsx(file_storage):
    wb = openpyxl.load_workbook(file_storage, data_only=True)
    ws = wb.active
    filas_iter = ws.iter_rows(values_only=True)
    header = [str(h).strip().lower() if h is not None else "" for h in next(filas_iter)]
    resultado = []
    for row in filas_iter:
        if not any(v not in (None, "") for v in row):
            continue
        resultado.append(dict(zip(header, row)))
    return resultado


MESES_LARGOS_ES = [
    "enero", "febrero", "marzo", "abril", "mayo", "junio",
    "julio", "agosto", "septiembre", "octubre", "noviembre", "diciembre",
]


def fecha_larga_es(fecha):
    """'2026-08-14' (date) -> '14 de agosto de 2026', sin depender del
    locale del sistema (no confiable en serverless)."""
    if not fecha:
        return ""
    return f"{fecha.day} de {MESES_LARGOS_ES[fecha.month - 1]} de {fecha.year}"


def normalizar(texto):
    return (texto or "").strip().upper()


def coincide_desarrollador(nombre_catalogo, nombre_asignado):
    """Compara un nombre de desarrollador tal como lo elige un admin del
    catálogo (Catálogos → Desarrolladores / desarrollador_asociado de una
    cuenta) contra el nombre tal como llega sincronizado en
    asignacion_de_clientes.desarrollador — a veces con nombre completo
    (con segundo nombre) donde el catálogo usa una versión corta, p.ej.
    catálogo "GRECIA AGUIRRE" vs asignación "GRECIA NATALY AGUIRRE" (mismo
    patrón real con "RUSSBETH" ⊂ "RUSSBETH HERNANDEZ", "MARA" ⊂ "MARA .",
    etc.). Un solo `!=` entre ambos dejaba a esas cuentas sin ver ninguna
    de sus cuentas/cotizaciones pese a estar bien asociadas. Empata si son
    iguales o si las palabras de uno son subconjunto de las del otro."""
    if not nombre_catalogo or not nombre_asignado:
        return False
    # Además, "Otros nombres" del catálogo (Catálogos → Desarrolladores):
    # la misma persona con nombres que no se contienen entre sí, p.ej.
    # "Silvana Abigail" (bookings) y "Silvana Rios" (asignación de clientes).
    alias = _alias_desarrolladores()
    lado_a = alias.get(normalizar(nombre_catalogo), {normalizar(nombre_catalogo)})
    lado_b = alias.get(normalizar(nombre_asignado), {normalizar(nombre_asignado)})
    for x in lado_a:
        a = set(x.split())
        for y in lado_b:
            b = set(y.split())
            if a and b and (a <= b or b <= a):
                return True
    return False


_CACHE_ALIAS_DESARROLLADORES = {"t": 0.0, "mapa": {}}


def _alias_desarrolladores():
    """{nombre normalizado: {todos los nombres de esa persona}} armado con
    catalogo_desarrolladores.otros_nombres. Se refresca cada 60 s; si la
    base no responde, se usa el último mapa (o vacío)."""
    ahora = time.time()
    if ahora - _CACHE_ALIAS_DESARROLLADORES["t"] < 60:
        return _CACHE_ALIAS_DESARROLLADORES["mapa"]
    mapa = {}
    try:
        db = get_db()
        try:
            filas = db.execute(
                "SELECT desarrollador, otros_nombres FROM catalogo_desarrolladores "
                "WHERE otros_nombres IS NOT NULL AND otros_nombres <> ''"
            ).fetchall()
        finally:
            db.close()
        for f in filas:
            grupo = {normalizar(f["desarrollador"])} | {normalizar(n) for n in f["otros_nombres"].split(",") if n.strip()}
            for n in grupo:
                mapa[n] = mapa.get(n, set()) | grupo
    except Exception:
        mapa = _CACHE_ALIAS_DESARROLLADORES["mapa"]
    _CACHE_ALIAS_DESARROLLADORES.update(t=ahora, mapa=mapa)
    return mapa


def json_para_js(datos):
    """json.dumps a salvo de </script> embebido dentro de un <script> inline."""
    return json.dumps(datos).replace("</", "<\\/")


def extraer_tipo_servicio(referencia):
    """El tipo de servicio (FCLI, LCLI, DA, AI, FTL, ...) es el tercer
    segmento de la referencia, ej. '2608-3798-FCLI' -> 'FCLI'."""
    partes = (referencia or "").split("-")
    if len(partes) >= 3:
        return "-".join(partes[2:]).strip().upper() or "Sin tipo"
    return "Sin tipo"


def descargar_bookings_cargolink(fecha_inicio, fecha_fin):
    """Se conecta a CargoLink, descarga el reporte de vendedores del rango
    dado y regresa una lista de dicts (uno por booking). No toca el disco."""
    usuario = (os.environ.get("CARGOLINK_USUARIO") or "").strip()
    password = (os.environ.get("CARGOLINK_PASSWORD") or "").strip()
    if not usuario or not password:
        raise RuntimeError("Faltan las variables de entorno CARGOLINK_USUARIO / CARGOLINK_PASSWORD.")

    headers = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)"}
    sesion = requests.Session()
    r_login = sesion.post(CARGOLINK_LOGIN_URL, data={"usuario": usuario, "password": password}, headers=headers, timeout=60)
    if r_login.status_code != 200 or '"activo"' not in r_login.text:
        raise RuntimeError("No se pudo iniciar sesión en CargoLink.")

    report_url = (
        f"{CARGOLINK_REPORT_URL}?fecha_inicio={fecha_inicio}&fecha_fin={fecha_fin}&"
        f"ejecutivo=undefined&vendedor=undefined&id_cliente=undefined&"
        f"sucursal=undefined&id_cliente_factura=undefined&status_booking=1,2"
    )
    res = sesion.get(report_url, headers=headers, timeout=120)
    if res.status_code != 200 or len(res.content) == 0:
        raise RuntimeError("Error al descargar el reporte desde CargoLink.")

    soup = BeautifulSoup(res.content, "html.parser")
    header_map = None
    bookings = []
    referencias_vistas = set()
    campos_necesarios = {
        "Referencia": "referencia", "Fecha de creacion": "fecha", "Vendedor": "vendedor",
        "Ejecutivo": "ejecutivo", "Venta por": "venta_por", "Cliente servicio": "cliente_servicio",
        "Venta": "venta", "Profit": "profit", "Margen": "margen",
    }

    for tr in soup.find_all("tr"):
        celdas = [td.get_text(strip=True) for td in tr.find_all(["th", "td"])]
        if not celdas:
            continue
        if len(celdas) == 1:
            continue  # fila de título ("REPORTE DE VENDEDORES")
        if "Referencia" in celdas or "Vendedor" in celdas:
            header_map = {i: nombre for i, nombre in enumerate(celdas)}
            continue
        if header_map is None:
            continue

        fila = {campos_necesarios[header_map[i]]: v for i, v in enumerate(celdas) if header_map.get(i) in campos_necesarios}
        if not fila.get("vendedor") or not fila.get("fecha"):
            continue

        # El reporte de CargoLink repite la misma fila (misma referencia,
        # mismo venta/profit) una vez por cada documento/línea asociada al
        # booking en vez de traer un renglón por booking — sin este filtro
        # se sumaba venta/profit varias veces por el mismo booking (hasta
        # 5x), inflando los totales de la plaza.
        referencia = (fila.get("referencia") or "").strip()
        if referencia and referencia in referencias_vistas:
            continue
        if referencia:
            referencias_vistas.add(referencia)

        fecha_texto = fila["fecha"].split(" ")[0]
        try:
            fecha_dt = datetime.strptime(fila["fecha"], "%Y-%m-%d %H:%M:%S")
        except ValueError:
            try:
                fecha_dt = datetime.strptime(fecha_texto, "%Y-%m-%d")
            except ValueError:
                continue

        def num(v):
            v = (v or "0").replace(",", "").replace("$", "").replace("%", "").strip()
            try:
                return float(v)
            except ValueError:
                return 0.0

        bookings.append({
            "mes": fecha_dt.strftime("%Y-%m"),
            "vendedor": fila["vendedor"],
            "referencia": fila.get("referencia", ""),
            "fecha": fecha_dt,
            "ejecutivo": fila.get("ejecutivo", ""),
            "venta_por": fila.get("venta_por", ""),
            "cliente_servicio": fila.get("cliente_servicio", ""),
            "venta": num(fila.get("venta")),
            "profit": num(fila.get("profit")),
            "margen": num(fila.get("margen")),
        })

    return bookings


def descargar_reporte_clientes_cargolink():
    """Se conecta a CargoLink, descarga el Reporte de Clientes (excel real,
    no HTML) y regresa una lista de dicts (uno por cliente). No toca el
    disco. Columnas del excel: FOLIO, RAZÓN SOCIAL, VENDEDOR, DESARROLLADOR,
    TIPO DE CLIENTE, SUCURSAL, FECHA DE CREACIÓN, CANT BOOKING,
    F. ÚLT. BOOKING (SUCURSAL no se usa, no está en asignacion_de_clientes)."""
    usuario = (os.environ.get("CARGOLINK_USUARIO") or "").strip()
    password = (os.environ.get("CARGOLINK_PASSWORD") or "").strip()
    if not usuario or not password:
        raise RuntimeError("Faltan las variables de entorno CARGOLINK_USUARIO / CARGOLINK_PASSWORD.")

    headers = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)"}
    sesion = requests.Session()
    r_login = sesion.post(CARGOLINK_LOGIN_URL, data={"usuario": usuario, "password": password}, headers=headers, timeout=60)
    if r_login.status_code != 200 or '"activo"' not in r_login.text:
        raise RuntimeError("No se pudo iniciar sesión en CargoLink.")

    res = sesion.get(
        CARGOLINK_REPORTE_CLIENTES_URL,
        params={"cliente": "", "t_cliente": "", "vendedor": "", "sucursal": "", "desarrollador": "", "industria": ""},
        headers=headers,
        timeout=120,
    )
    if res.status_code != 200 or len(res.content) == 0:
        raise RuntimeError("Error al descargar el Reporte de Clientes desde CargoLink.")

    wb = openpyxl.load_workbook(io.BytesIO(res.content), data_only=True)
    ws = wb.active

    def parse_fecha(v):
        if not v:
            return None
        if isinstance(v, datetime):
            return v
        texto = str(v).strip()
        for formato in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
            try:
                return datetime.strptime(texto, formato)
            except ValueError:
                continue
        return None

    header = None
    clientes = []
    for row in ws.iter_rows(values_only=True):
        if header is None:
            if row and row[0] == "FOLIO":
                header = [str(h).strip() if h is not None else "" for h in row]
            continue
        if not row or row[0] is None:
            continue

        dato = dict(zip(header, row))
        try:
            folio = int(dato.get("FOLIO"))
        except (TypeError, ValueError):
            continue

        clientes.append({
            "folio": folio,
            "razon_social": (dato.get("RAZÓN SOCIAL") or "").strip() or "(sin nombre)",
            "vendedor": (dato.get("VENDEDOR") or "").strip() or None,
            "desarrollador": (dato.get("DESARROLLADOR") or "").strip() or None,
            "tipo_cliente": (dato.get("TIPO DE CLIENTE") or "").strip() or None,
            # fecha_creacion es NOT NULL en la tabla; si CargoLink no trae
            # una fecha parseable (no debería pasar, pero por seguridad),
            # se usa el momento de la descarga en vez de mandar NULL.
            "fecha_creacion": parse_fecha(dato.get("FECHA DE CREACIÓN")) or datetime.now(TZ_LOCAL),
            "cant_booking": int(dato.get("CANT BOOKING") or 0),
            "fecha_ultimo_booking": parse_fecha(dato.get("F. ÚLT. BOOKING")),
        })

    return clientes


def _conectar_liq_vendedor_cargolink():
    """Login a CargoLink + token de sesión del módulo Liquidación de
    vendedores (m=150). Compartido por listar_folios_liquidacion_cargolink
    y descargar_liquidacion_vendedor_cargolink."""
    usuario = (os.environ.get("CARGOLINK_USUARIO") or "").strip()
    password = (os.environ.get("CARGOLINK_PASSWORD") or "").strip()
    if not usuario or not password:
        raise RuntimeError("Faltan las variables de entorno CARGOLINK_USUARIO / CARGOLINK_PASSWORD.")

    headers = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)"}
    sesion = requests.Session()
    r_login = sesion.post(CARGOLINK_LOGIN_URL, data={"usuario": usuario, "password": password}, headers=headers, timeout=60)
    if r_login.status_code != 200 or '"activo"' not in r_login.text:
        raise RuntimeError("No se pudo iniciar sesión en CargoLink.")

    r_pagina = sesion.get(f"{CARGOLINK_LIQ_VENDEDOR_URL}?m=150", headers=headers, timeout=60)
    match_token = re.search(r"token=([a-f0-9]{32}\d*)", r_pagina.text)
    if not match_token:
        raise RuntimeError("No se pudo obtener el token de sesión de Liquidación de Vendedores.")
    return sesion, headers, match_token.group(1)


def listar_folios_liquidacion_cargolink():
    """Lista los folios (folio, descripción) disponibles en Egresos →
    Liquidación de vendedores, para el selector de carga."""
    sesion, headers, token = _conectar_liq_vendedor_cargolink()
    r_lista = sesion.post(
        f"https://fwd.cargolink.mx/ws/cliente_conexion.php?token={token}&cat=apiLiquidacion&fn=consultaLiqVendedor",
        json={},
        headers={"Content-Type": "application/json"},
        timeout=60,
    )
    if r_lista.status_code != 200:
        raise RuntimeError("Error al consultar la lista de liquidaciones en CargoLink.")
    folios = [
        {"folio": int(f["folio_int"]), "descripcion": f.get("nombre") or ""}
        for f in r_lista.json().get("values", [])
        if int(f["folio_int"]) >= 40
    ]
    folios.sort(key=lambda f: f["folio"], reverse=True)
    return folios


def descargar_liquidacion_vendedor_cargolink(folio):
    """Se conecta a CargoLink, ubica el folio dado en Egresos → Liquidación
    de vendedores (m=150) y descarga su detalle línea por línea (uno por
    booking). No toca el disco. Regresa {folio, descripcion, detalle}."""
    sesion, headers, token = _conectar_liq_vendedor_cargolink()

    r_lista = sesion.post(
        f"https://fwd.cargolink.mx/ws/cliente_conexion.php?token={token}&cat=apiLiquidacion&fn=consultaLiqVendedor",
        json={},
        headers={"Content-Type": "application/json"},
        timeout=60,
    )
    if r_lista.status_code != 200:
        raise RuntimeError("Error al consultar la lista de liquidaciones en CargoLink.")
    fila_folio = next(
        (f for f in r_lista.json().get("values", []) if str(f.get("folio_int")) == str(folio)), None
    )
    if fila_folio is None:
        raise RuntimeError(f"No se encontró el folio {folio} en Liquidación de vendedores.")

    id_liq = fila_folio["id_liq_vendedor"]
    descripcion = fila_folio.get("nombre") or ""

    r_excel = sesion.get(
        f"{CARGOLINK_LIQ_VENDEDOR_URL}excel_detalle.php?token={token}&id_liq={id_liq}",
        headers=headers,
        timeout=60,
    )
    if r_excel.status_code != 200 or len(r_excel.content) == 0:
        raise RuntimeError("Error al descargar el detalle de la liquidación desde CargoLink.")

    def num(v):
        v = (v or "0").replace(",", "").replace("$", "").strip()
        try:
            return float(v)
        except ValueError:
            return 0.0

    soup = BeautifulSoup(r_excel.content.decode("utf-8-sig", errors="replace"), "html.parser")
    tabla = soup.find("table")
    filas_html = tabla.find_all("tr") if tabla else []

    detalle = []
    header_visto = False
    for tr in filas_html:
        celdas = [c.get_text(strip=True) for c in tr.find_all(["th", "td"])]
        if not celdas:
            continue
        if celdas[0] == "Booking":
            header_visto = True
            continue
        if not header_visto or celdas[0] == "" or len(celdas) < 9:
            continue  # fila de totales al final, o de encabezado/folio arriba de la tabla
        profit = num(celdas[2])
        detalle.append({
            "booking": celdas[0],
            "folio_cobro": celdas[1],
            "profit": profit,
            "vendedor": celdas[3],
            "pct_vendedor": num(celdas[4]),
            "total_vendedor": num(celdas[5]),
            "desarrollador": celdas[6],
            # La comisión del desarrollador ya no viene de CargoLink: se
            # calcula aquí como profit * 0.02.
            "pct_desarrollador": 2.0 if celdas[6] else None,
            "total_desarrollador": round(profit * 0.02, 2) if celdas[6] else 0.0,
        })

    return {"folio": int(folio), "descripcion": descripcion, "detalle": detalle}


def _conectar_pagos_cargolink():
    """Login a CargoLink + token de sesión del módulo Egresos → Pagos
    (m=49). Compartido por las funciones de proveedores/pagos/adjuntar
    comprobante del módulo de Recibos de Pago."""
    usuario = (os.environ.get("CARGOLINK_USUARIO") or "").strip()
    password = (os.environ.get("CARGOLINK_PASSWORD") or "").strip()
    if not usuario or not password:
        raise RuntimeError("Faltan las variables de entorno CARGOLINK_USUARIO / CARGOLINK_PASSWORD.")

    headers = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)"}
    sesion = requests.Session()
    r_login = sesion.post(CARGOLINK_LOGIN_URL, data={"usuario": usuario, "password": password}, headers=headers, timeout=60)
    if r_login.status_code != 200 or '"activo"' not in r_login.text:
        raise RuntimeError("No se pudo iniciar sesión en CargoLink.")

    r_pagina = sesion.get(f"{CARGOLINK_PAGOS_URL}?m=49", headers=headers, timeout=60)
    match_token = re.search(r"token=([a-f0-9]{32}\d*)", r_pagina.text)
    if not match_token:
        raise RuntimeError("No se pudo obtener el token de sesión de Egresos → Pagos.")
    return sesion, headers, match_token.group(1)


def obtener_proveedores_cargolink():
    """Catálogo completo de proveedores dado de alta en CargoLink (Egresos
    → Pagos → filtro Proveedor), para cotejar contra lo que se lee de un
    recibo."""
    sesion, headers, token = _conectar_pagos_cargolink()
    r = sesion.post(
        f"https://fwd.cargolink.mx/ws/cliente_conexion.php?token={token}&cat=api&fn=consultaProveedor",
        json={}, headers={"Content-Type": "application/json"}, timeout=60,
    )
    if r.status_code != 200:
        raise RuntimeError("Error al consultar el catálogo de proveedores en CargoLink.")
    return r.json().get("valores", [])


def _normalizar_texto_proveedor(texto):
    texto = (texto or "").upper()
    texto = re.sub(r"[^A-Z0-9 ]", " ", texto)
    return re.sub(r"\s+", " ", texto).strip()


_RFC_GENERICOS = {"XEXX010101000", "XAXX010101000"}
_PALABRAS_RAZON_IGNORAR = {"SA", "DE", "CV", "S", "A", "C", "V", "RL", "SAPI", "LTD", "INC", "LLC", "CO", "THE", "Y", "SC"}
# Palabras que por sí solas no identifican a un proveedor ("C&A MEXICO" no
# debe empatar con "MAERSK MEXICO" solo por "MEXICO").
_PALABRAS_RAZON_GENERICAS = {
    "MEXICO", "MEXICANA", "LOGISTICS", "LOGISTIC", "LOGISTICA", "LOGISTICO", "TRANSPORTES", "TRANSPORTE", "GLOBAL",
    "SERVICES", "SERVICIOS", "SERVICE", "GROUP", "GRUPO", "CARGO", "INTERNATIONAL", "INTERNACIONAL", "SHIPPING",
    "LINE", "LINES", "EXPRESS", "COMPANY", "CORPORATION", "AGENCY", "LIMITED", "SOLUTIONS", "FREIGHT",
}


def _palabras_razon(texto):
    return {w for w in _normalizar_texto_proveedor(texto).split() if w not in _PALABRAS_RAZON_IGNORAR and len(w) > 1}


_CATALOGO_NORMALIZADO = {"id": None, "filas": []}
_CACHE_EMPAREJAR = {}


def _catalogo_normalizado(proveedores):
    """Normaliza el catálogo una sola vez por lista (son ~2,800 proveedores)."""
    if _CATALOGO_NORMALIZADO["id"] is not proveedores:
        filas = []
        for p in proveedores:
            razon = _normalizar_texto_proveedor(p.get("razonsocial"))
            if razon:
                filas.append((p, razon, _palabras_razon(razon), (p.get("rfc") or "").strip().upper(), _prefijos(razon)))
        _CATALOGO_NORMALIZADO.update(id=proveedores, filas=filas)
        _CACHE_EMPAREJAR.clear()
    return _CATALOGO_NORMALIZADO["filas"]


def _prefijos(texto):
    """Inicios (4 letras) de las palabras de un nombre: prefiltro barato para
    no comparar a fondo contra los ~2,800 proveedores del catálogo."""
    return {w[:4] for w in texto.split() if len(w) >= 3 and w not in _PALABRAS_RAZON_IGNORAR}


def _similitud(a, b):
    if not a:
        return 0
    sm = difflib.SequenceMatcher(None, a, b)
    # Filtros baratos primero: si ni la cota superior llega a 0.5, no vale
    # la pena el cálculo completo (es lo que hacía lenta la búsqueda).
    if sm.real_quick_ratio() < 0.5 or sm.quick_ratio() < 0.5:
        return 0
    return sm.ratio()


def emparejar_proveedores_cargolink(nombre_extraido, nombre_archivo, proveedores, top=5, rfc=None):
    """Ordena el catálogo de proveedores de CargoLink por similitud contra
    el proveedor que leyó la IA del recibo y, como respaldo, contra el
    nombre del archivo (a veces uno de los dos viene incompleto) — se toma
    el mejor de los puntajes por proveedor: parecido del texto, palabras
    del catálogo contenidas en lo leído, o RFC idéntico (= 100%)."""
    filas = _catalogo_normalizado(proveedores)
    llave = (nombre_extraido, nombre_archivo, rfc, top)
    if llave in _CACHE_EMPAREJAR:
        return [dict(c) for c in _CACHE_EMPAREJAR[llave]]

    objetivo_1 = _normalizar_texto_proveedor(nombre_extraido)
    objetivo_2 = _normalizar_texto_proveedor(os.path.splitext(nombre_archivo)[0])
    palabras_obj = _palabras_razon(nombre_extraido) | _palabras_razon(os.path.splitext(nombre_archivo)[0])
    rfc_objetivo = (rfc or "").strip().upper()
    if rfc_objetivo in _RFC_GENERICOS:
        rfc_objetivo = ""

    prefijos_obj = _prefijos(objetivo_1) | _prefijos(objetivo_2)
    candidatos = []
    for p, razon, palabras_cat, rfc_cat, prefijos_cat in filas:
        if not (prefijos_cat & prefijos_obj) and not (rfc_objetivo and rfc_cat == rfc_objetivo):
            continue
        score = max(_similitud(objetivo_1, razon), _similitud(objetivo_2, razon))
        # Palabras significativas del catálogo contenidas en lo leído (p.ej.
        # "EVERGREEN SHIPPING AGENCY MEXICO" dentro de "EVERGREEN SHIPPING
        # AGENCY MEXICO SA DE C", o "AMACARGA" en el nombre del archivo).
        if palabras_cat - _PALABRAS_RAZON_GENERICAS:
            cubiertas = len(palabras_cat & palabras_obj) / len(palabras_cat)
            if cubiertas == 1:
                score = max(score, 0.9 + min(len(palabras_cat), 5) * 0.01)
            else:
                score = max(score, cubiertas * 0.8)
        if rfc_objetivo and rfc_cat == rfc_objetivo:
            score = 1.0
        if score <= 0:
            continue
        candidatos.append({"id_proveedor": p["id_proveedor"], "razonsocial": p["razonsocial"], "score": round(score, 3)})
    candidatos.sort(key=lambda c: c["score"], reverse=True)
    _CACHE_EMPAREJAR[llave] = candidatos[:top]
    return [dict(c) for c in candidatos[:top]]


_CANDADO_SESION_PAGOS = threading.Lock()


def _pagina_pagos_cargolink(body, pagina, conexion):
    """Una página (40 registros) de Egresos → Pagos. `conexion` es una lista
    [sesion, headers, token] que se renueva en el lugar si CargoLink
    invalida la sesión (solo permite una por usuario: si otro proceso entra,
    la nuestra responde {"status_conexion": "Invalida"} con cero resultados)."""
    for intento in range(4):
        sesion, headers, token = conexion
        r = sesion.post(
            f"https://fwd.cargolink.mx/ws/cliente_conexion.php?token={token}&cat=api2&fn=consulaPagoProveedores&limit={pagina}",
            json=body, headers={"Content-Type": "application/json"}, timeout=60,
        )
        if r.status_code != 200:
            raise RuntimeError("Error al consultar los pagos en CargoLink.")
        datos = r.json()
        if datos.get("status_conexion") == "Invalida":
            if intento < 3:
                # A veces un login recién hecho nace inválido y el siguiente
                # sí funciona (comprobado): se reintenta con pausa corta. Con
                # consultas en paralelo solo UN hilo renueva la sesión (cada
                # login invalida el anterior); los demás toman el token nuevo.
                with _CANDADO_SESION_PAGOS:
                    if conexion[2] == token:
                        time.sleep(1.5)
                        conexion[:] = _conectar_pagos_cargolink()
                continue
            raise RuntimeError("CargoLink cerró la sesión (alguien más entró con el mismo usuario). Intenta de nuevo.")
        return datos
    return {}


def descargar_pagos_cargolink(fecha_ini, fecha_fin, conexion, presupuesto_segundos=40):
    """TODOS los pagos (de cualquier proveedor, incluidos 'Otros Retiros'
    como la nómina) entre dos fechas, bajando las páginas en paralelo.
    Regresa (pagos, completo): completo=False si alguna página no alcanzó
    a responder dentro del presupuesto de tiempo."""
    from concurrent.futures import ThreadPoolExecutor, as_completed, TimeoutError as FuturesTimeout
    inicio = time.time()
    body = {"filtros": {}, "filtros2": {"fechaini": fecha_ini, "fechafin": fecha_fin}, "filtros3": {}}
    primera = _pagina_pagos_cargolink(body, 0, conexion)
    pagos = list(primera.get("valores", []))
    paginas = (int(primera.get("total") or 0) + 39) // 40
    if paginas <= 1:
        return pagos, True
    pool = ThreadPoolExecutor(max_workers=8)
    futuros = [pool.submit(_pagina_pagos_cargolink, body, n, conexion) for n in range(1, paginas)]
    recibidas = 0
    try:
        for fut in as_completed(futuros, timeout=max(1, presupuesto_segundos - (time.time() - inicio))):
            try:
                pagos += fut.result().get("valores", [])
                recibidas += 1
            except (RuntimeError, requests.RequestException, ValueError):
                pass
    except FuturesTimeout:
        pass
    pool.shutdown(wait=False, cancel_futures=True)
    unicos = {p["Id"]: p for p in pagos}
    return list(unicos.values()), recibidas == paginas - 1


def buscar_pagos_proveedor_cargolink(id_proveedor, fecha, dias_ventana=RECIBO_PAGO_VENTANA_DIAS, dias_despues=None, conexion=None):
    """Movimientos bancarios (Pagos) de un proveedor en CargoLink dentro de
    una ventana de días alrededor de la fecha leída del recibo — para poder
    cotejar por monto/moneda y elegir a cuál adjuntar el comprobante.
    `dias_despues` permite una ventana asimétrica (Cuentas por pagar suele
    registrar el pago en CargoLink días después de hecha la transferencia).
    `conexion` reutiliza un login ya hecho: una lista [sesion, headers, token]
    que se renueva en el lugar si CargoLink invalida la sesión (solo permite
    una sesión por usuario: si otro proceso entra, la nuestra responde
    {"status_conexion": "Invalida"} con cero resultados)."""
    if conexion is None:
        conexion = list(_conectar_pagos_cargolink())
    sesion, headers, token = conexion
    fecha_ini = fecha_fin = ""
    if fecha:
        try:
            fecha_dt = datetime.strptime(fecha, "%Y-%m-%d").date()
            fecha_ini = (fecha_dt - timedelta(days=dias_ventana)).isoformat()
            fecha_fin = (fecha_dt + timedelta(days=dias_ventana if dias_despues is None else dias_despues)).isoformat()
        except ValueError:
            pass
    body = {
        "filtros": {},
        "filtros2": {"fechaini": fecha_ini, "fechafin": fecha_fin},
        "filtros3": {"id_proveedor": str(id_proveedor)},
    }
    # CargoLink pagina de 40 en 40 ("limit" es el número de página).
    datos = _pagina_pagos_cargolink(body, 0, conexion)
    pagos = datos.get("valores", [])
    total = int(datos.get("total") or 0)
    pagina = 1
    while len(pagos) < total and pagina < 10:
        mas = _pagina_pagos_cargolink(body, pagina, conexion).get("valores", [])
        if not mas:
            break
        pagos += mas
        pagina += 1
    return pagos


def pagos_con_facturas_ligadas_cargolink(id_proveedor):
    """Igual que buscar_pagos_proveedor_cargolink(id_proveedor, fecha=None)
    pero, para cada pago, agrega la lista de facturas de proveedor a las que
    CargoLink lo tiene aplicado (cat=api2&fn=buscarDocumentosLigadosalPagoProv
    &id_mov_bancario=...) — es el mismo dato que se ve en el PDF del
    comprobante ("Folio/Fecha/Referencia/Afectación/$ Saldo"), pero vía API
    en vez de tener que abrir cada PDF. Un pago puede cubrir varias facturas
    (por ejemplo una renta con 3 facturas del mismo mes)."""
    sesion, headers, token = _conectar_pagos_cargolink()
    body = {"filtros": {}, "filtros2": {"fechaini": "", "fechafin": ""}, "filtros3": {"id_proveedor": str(id_proveedor)}}
    r = sesion.post(
        f"https://fwd.cargolink.mx/ws/cliente_conexion.php?token={token}&cat=api2&fn=consulaPagoProveedores&limit=0",
        json=body, headers={"Content-Type": "application/json"}, timeout=60,
    )
    if r.status_code != 200:
        raise RuntimeError("Error al consultar los pagos del proveedor en CargoLink.")
    pagos = r.json().get("valores", [])

    for pago in pagos:
        pago["facturas_ligadas"] = []
        try:
            r_lig = sesion.get(
                f"https://fwd.cargolink.mx/ws/cliente_conexion.php?token={token}&cat=api2&fn=buscarDocumentosLigadosalPagoProv&id_mov_bancario={pago['Id']}",
                headers=headers, timeout=30,
            )
            if r_lig.status_code == 200:
                pago["facturas_ligadas"] = r_lig.json().get("valores") or []
        except (requests.RequestException, ValueError):
            pass  # si falla para un pago puntual, se sigue con el resto

    return pagos


def adjuntar_comprobante_pago_cargolink(id_mov_banco, nombre_archivo, contenido, tipo_mime):
    """Sube el PDF/imagen del recibo como evidencia de un movimiento
    bancario (Pago) ya existente en CargoLink — el mismo endpoint que usa
    el botón 'Subir Comprobante Pago' en Egresos → Pagos."""
    sesion, headers, token = _conectar_pagos_cargolink()
    # El backend de CargoLink espera el campo como arreglo ("files[]"): con
    # el nombre "files" a secas guarda el PDF en su servidor pero NO lo
    # vincula al movimiento bancario (confirmado en pruebas reales).
    archivos = {"files[]": (nombre_archivo, contenido, tipo_mime)}
    r = sesion.post(
        f"https://fwd.cargolink.mx/ws/uploadEvidenciasMovBanco.php?token={token}&id_movBanco={id_mov_banco}",
        files=archivos, headers=headers, timeout=90,
    )
    if r.status_code != 200:
        raise RuntimeError(f"CargoLink respondió {r.status_code} al subir el comprobante.")
    if '"Invalida"' in r.text:
        raise RuntimeError("CargoLink cerró la sesión antes de subir el comprobante (alguien más entró con el mismo usuario). Intenta de nuevo.")
    return r


def extraer_datos_recibo_ia(nombre_archivo, contenido, tipo_mime):
    """Manda el recibo (PDF o imagen) a la API de Claude para leer monto,
    moneda, proveedor (beneficiario del pago, no AV2) y fecha de la
    operación. Regresa {"monto": float, "moneda": str, "proveedor": str,
    "fecha": "YYYY-MM-DD" | None}."""
    api_key = (os.environ.get("ANTHROPIC_API_KEY") or "").strip()
    if not api_key:
        raise RuntimeError("Falta la variable de entorno ANTHROPIC_API_KEY para poder leer recibos con IA.")

    es_pdf = tipo_mime == "application/pdf"
    bloque_archivo = {
        "type": "document" if es_pdf else "image",
        "source": {"type": "base64", "media_type": tipo_mime, "data": base64.b64encode(contenido).decode("ascii")},
    }
    prompt = (
        "Este archivo es un recibo o comprobante de pago (transferencia bancaria, recibo de nómina a un "
        "tercero, factura pagada, etc). Quien paga es AV2 LOGISTICS SA DE CV (o simplemente 'AV2') — AV2 "
        "NUNCA es el proveedor, sin importar qué tan prominente aparezca su nombre. "
        "Extrae exactamente estos 4 datos:\n"
        "- monto: el importe total de la operación (numérico, sin comas ni símbolo de moneda).\n"
        "- moneda: código de 3 letras (MXN, USD, etc). Si el documento dice MXP, repórtalo como MXN.\n"
        "- proveedor: el nombre de quien RECIBE el pago (el titular/beneficiario de la cuenta de depósito o "
        "destino — nunca la cuenta de retiro/origen, y nunca AV2).\n"
        "- fecha: la fecha de aplicación u operación del pago, en formato YYYY-MM-DD.\n"
        "- rfc: el RFC del beneficiario si aparece (vacío si no).\n"
        "- referencia: el concepto de pago / descripción que identifica qué se pagó (factura, BL, booking); "
        "si hay varios, sepáralos con coma. Vacío si no hay.\n\n"
        "Si el beneficiario es la propia AV2 (traspaso entre cuentas propias), pon proveedor = \"AV2 LOGISTICS SA DE CV\".\n"
        "Responde ÚNICAMENTE con un JSON, sin texto adicional ni bloque de código, con este formato exacto: "
        '{"monto": 1234.56, "moneda": "MXN", "proveedor": "NOMBRE DEL PROVEEDOR", "fecha": "2026-01-31", "rfc": "", "referencia": ""}'
    )
    headers = {
        "x-api-key": api_key,
        "anthropic-version": "2023-06-01",
        "anthropic-beta": "pdfs-2024-09-25",
        "Content-Type": "application/json",
    }
    payload = {
        "model": "claude-haiku-4-5-20251001",
        "max_tokens": 500,
        "messages": [{"role": "user", "content": [bloque_archivo, {"type": "text", "text": prompt}]}],
    }
    resp = requests.post("https://api.anthropic.com/v1/messages", headers=headers, json=payload, timeout=90)
    if resp.status_code != 200:
        raise RuntimeError(f"Error al leer el recibo con IA: {resp.status_code} {resp.text[:300]}")
    data = resp.json()
    texto = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text").strip()
    texto = re.sub(r"^```(json)?|```$", "", texto, flags=re.MULTILINE).strip()
    try:
        extraido = json.loads(texto)
    except json.JSONDecodeError:
        raise RuntimeError(f"La IA no regresó un JSON válido: {texto[:300]}")
    try:
        monto = float(extraido.get("monto") or 0)
    except (TypeError, ValueError):
        monto = 0.0
    return {
        "monto": monto,
        "moneda": (extraido.get("moneda") or "").strip().upper() or "MXN",
        "proveedor": (extraido.get("proveedor") or "").strip(),
        "fecha": extraido.get("fecha") or None,
        "rfc": (extraido.get("rfc") or "").strip().upper(),
        "referencia": (extraido.get("referencia") or "").strip(),
    }


RECIBO_PAGO_DIAS_ANTES = 7     # el pago en CargoLink rara vez se registra antes de la transferencia
RECIBO_PAGO_DIAS_DESPUES = 30  # ...pero sí puede registrarse varias semanas después


def es_traspaso_propio(proveedor, nombre_archivo):
    """Traspaso entre cuentas propias de AV2 (p.ej. 'TRASPASO A MONEX'):
    no hay proveedor ni pago que cotejar en CargoLink."""
    prov = _normalizar_texto_proveedor(proveedor)
    archivo = _normalizar_texto_proveedor(nombre_archivo)
    return prov.startswith("AV2 LOGISTICS") or archivo.startswith("TRASPASO")


def proveedores_recibo(proveedor, nombre_archivo, proveedores, rfc=None, id_proveedor_fijo=None):
    """(candidatos_proveedor, ids a revisar) para un recibo. Si hay varias
    altas casi iguales del mismo proveedor (p.ej. dos de Evergreen) se
    revisan hasta 3."""
    candidatos = emparejar_proveedores_cargolink(proveedor, nombre_archivo, proveedores, rfc=rfc) if proveedores is not None else []
    if id_proveedor_fijo:
        return candidatos, [str(id_proveedor_fijo)]
    if candidatos and candidatos[0]["score"] >= 0.82:
        mejor = candidatos[0]["score"]
        return candidatos, [c["id_proveedor"] for c in candidatos if c["score"] >= 0.82 and mejor - c["score"] < 0.12][:3]
    return candidatos, []


def _fecha_txt(fecha):
    return fecha.isoformat() if hasattr(fecha, "isoformat") else fecha


def ventana_recibo(fecha):
    """(desde, hasta) en texto YYYY-MM-DD donde se busca el pago de un recibo."""
    try:
        f = datetime.strptime(_fecha_txt(fecha), "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return None, None
    return (f - timedelta(days=RECIBO_PAGO_DIAS_ANTES)).isoformat(), (f + timedelta(days=RECIBO_PAGO_DIAS_DESPUES)).isoformat()


def _mismo_monto(p, monto, moneda):
    return p.get("moneda_mov") == moneda and abs(float(p.get("Total") or 0) - float(monto or 0)) < 0.5


def verificar_monto_en_pdf(contenido, tipo_mime, monto):
    """True si el monto que leyó la IA aparece textual en el PDF (p.ej.
    "20,000.93"), False si no aparece, None si no se puede saber (imagen o
    PDF escaneado sin texto). Sirve para detectar lecturas equivocadas."""
    if tipo_mime != "application/pdf" or monto is None:
        return None
    try:
        import pypdf
        texto = " ".join(pg.extract_text() or "" for pg in pypdf.PdfReader(io.BytesIO(bytes(contenido))).pages)
    except Exception:
        return None
    objetivo = float(monto)
    for token in re.findall(r"\d[\d.,]*\d|\d", texto):
        # Formato americano (20,000.93), europeo (1.200,00) o entero (250).
        variantes = {token.replace(",", ""), token.replace(".", "").replace(",", ".")}
        for v in variantes:
            try:
                if abs(float(v) - objetivo) < 0.005:
                    return True
            except ValueError:
                pass
    return False


RECIBO_TOLERANCIA_PCT = 0.02   # aproximado: hasta 2% de diferencia...
RECIBO_TOLERANCIA_MIN = 50.0   # ...o hasta $50 (comisiones, redondeos), lo que sea mayor


def propuestas_mismo_proveedor(monto, moneda, pagos_proveedor):
    """Cuando no hay un pago del proveedor con el monto EXACTO:
    - 'suma': 2 a 5 pagos sin comprobante del mismo proveedor que suman el
      monto del recibo (una transferencia que cubre varias facturas que en
      CargoLink se capturaron como pagos separados).
    - 'aproximado': un pago sin comprobante del mismo proveedor con
      diferencia de hasta 2% o $50.
    Regresa una lista de candidatos sintéticos (dicts como los de CargoLink,
    con 'Id' = ids separados por coma para las sumas)."""
    libres = [p for p in pagos_proveedor if p.get("moneda_mov") == moneda and not p.get("url_pago")]
    salida = []
    if 2 <= len(libres) <= 15:
        for k in range(2, min(5, len(libres)) + 1):
            for combo in itertools.combinations(libres, k):
                total = sum(float(p.get("Total") or 0) for p in combo)
                if abs(total - float(monto)) < 0.5:
                    salida.append({
                        "Id": ",".join(str(p["Id"]) for p in combo), "tipo": "suma",
                        "Fecha": min(p["Fecha"] for p in combo), "Total": f"{total:.2f}", "moneda_mov": moneda,
                        "Nombre": f"Suma de {k} pagos de {combo[0].get('Nombre')}: "
                                  + " + ".join(f"{p['Id']} (${float(p['Total']):,.2f})" for p in combo),
                    })
                    if len(salida) >= 3:
                        return salida
    tolerancia = max(RECIBO_TOLERANCIA_PCT * float(monto), RECIBO_TOLERANCIA_MIN)
    for p in sorted(libres, key=lambda p: abs(float(p.get("Total") or 0) - float(monto))):
        dif = float(p.get("Total") or 0) - float(monto)
        if 0.5 <= abs(dif) <= tolerancia:
            salida.append(dict(p, tipo="aproximado", Nombre=f"{p.get('Nombre')} — diferencia ${dif:+,.2f}"))
    return salida


def pago_recurrente_anterior(monto, moneda, fecha, id_proveedor, pagos_periodo):
    """Último pago ANTERIOR del mismo proveedor con el mismo monto (p.ej. la
    renta o el pago mensual de una persona): ayuda a explicar que falta
    capturar el pago de este periodo."""
    if not id_proveedor or not pagos_periodo:
        return None
    # Solo pagos ANTERIORES a la ventana del recibo: uno dentro de la ventana
    # con comprobante es, casi seguro, el de este mismo recibo ya adjuntado.
    corte = ventana_recibo(fecha)[0] or "0000"
    previos = [
        p for p in pagos_periodo
        if str(p.get("id_proveedor")) == str(id_proveedor) and _mismo_monto(p, monto, moneda)
        and (p.get("Fecha") or "")[:10] < corte and p.get("url_pago")
    ]
    return max(previos, key=lambda p: p["Fecha"]) if previos else None


def cotejar_recibo_pago(monto, moneda, proveedor, fecha, nombre_archivo, proveedores, rfc=None,
                        id_proveedor_fijo=None, conexion=None, pagos_periodo=None):
    """Busca a qué pago de CargoLink corresponde un recibo. Regresa
    (candidatos_proveedor, id_proveedor_elegido, candidatos_pago, id_pago_elegido, origen).

    1. Por proveedor (RFC / nombre): mismo monto y moneda, sin comprobante,
       de 7 días antes a 30 días después → origen 'proveedor' (confiable,
       entra al botón de adjuntar en bloque).
    2. Si el proveedor no se reconoce (apodos en nóminas, nombres
       distintos) o no hay coincidencia con él: se busca en TODOS los pagos
       del periodo por monto + moneda + fecha → origen 'fecha_monto' (es una
       propuesta: se confirma uno por uno).
    `pagos_periodo` = descargar_pagos_cargolink(...) ya hecho; si no se da,
    se consulta lo necesario."""
    candidatos_proveedor, ids = proveedores_recibo(proveedor, nombre_archivo, proveedores, rfc, id_proveedor_fijo)
    desde, hasta = ventana_recibo(fecha)
    if conexion is None:
        conexion = list(_conectar_pagos_cargolink())

    def en_ventana(p):
        f = (p.get("Fecha") or "")[:10]
        return not desde or desde <= f <= hasta

    elegido, pagos_elegido = (ids[0] if ids else None), []
    for i, id_prov in enumerate(ids):
        if pagos_periodo is not None:
            pagos = [p for p in pagos_periodo if str(p.get("id_proveedor")) == str(id_prov) and en_ventana(p)]
        else:
            pagos = buscar_pagos_proveedor_cargolink(
                id_prov, _fecha_txt(fecha), dias_ventana=RECIBO_PAGO_DIAS_ANTES, dias_despues=RECIBO_PAGO_DIAS_DESPUES, conexion=conexion
            )
        coincidencias = [p for p in pagos if _mismo_monto(p, monto, moneda) and not p.get("url_pago")]
        if i == 0 or coincidencias or (pagos and not pagos_elegido):
            elegido, pagos_elegido = id_prov, pagos
        if len(coincidencias) == 1:
            return candidatos_proveedor, id_prov, pagos, coincidencias[0]["Id"], "proveedor"
        if coincidencias:
            break  # varias del mismo monto: que el usuario elija

    # Mismo proveedor sin monto exacto: suma de varios pagos o aproximado.
    propuestas = propuestas_mismo_proveedor(monto, moneda, pagos_elegido) if elegido else []
    sumas = [p for p in propuestas if p["tipo"] == "suma"]
    if len(sumas) == 1:
        return candidatos_proveedor, elegido, sumas + pagos_elegido, sumas[0]["Id"], "suma"

    # Respaldo: cualquier pago del periodo con el mismo monto y moneda.
    if pagos_periodo is None and desde:
        pagos_periodo, _ = descargar_pagos_cargolink(desde, hasta, conexion, presupuesto_segundos=25)
    if not pagos_periodo and not propuestas:
        return candidatos_proveedor, elegido, pagos_elegido, None, None
    try:
        f0 = datetime.strptime(_fecha_txt(fecha), "%Y-%m-%d").date()
    except (TypeError, ValueError):
        f0 = None

    def distancia(p):
        try:
            return abs((datetime.strptime(p["Fecha"][:10], "%Y-%m-%d").date() - f0).days) if f0 else 0
        except (KeyError, ValueError):
            return 999

    mismos = sorted(
        (p for p in (pagos_periodo or []) if _mismo_monto(p, monto, moneda) and en_ventana(p)),
        key=lambda p: (bool(p.get("url_pago")), distancia(p)),
    )[:8]
    if not mismos:
        aproximados = [p for p in propuestas if p["tipo"] == "aproximado"]
        if aproximados:
            # El más cercano se propone; se confirma a mano (no entra al bloque).
            return candidatos_proveedor, elegido, propuestas + pagos_elegido, aproximados[0]["Id"], "aproximado"
        if propuestas:
            return candidatos_proveedor, elegido, propuestas + pagos_elegido, None, "suma"
        return candidatos_proveedor, elegido, pagos_elegido, None, None
    libres = [p for p in mismos if not p.get("url_pago")]
    # Solo coincide el monto (y la moneda): se PROPONE el pago libre más
    # cercano a la fecha aunque haya varios o sea de otro proveedor — el
    # usuario abre el PDF, revisa la ficha del pago y decide (nunca entra al
    # adjuntado en bloque).
    if libres:
        return candidatos_proveedor, str(libres[0].get("id_proveedor") or "0"), mismos, libres[0]["Id"], "fecha_monto"
    return candidatos_proveedor, elegido, mismos, None, "fecha_monto"


def descargar_concentrado_cobros_cargolink(fecha_ini, fecha_fin):
    """Se conecta a CargoLink, consulta Ingresos → Reporte de Cobros (m=48)
    para el rango de fechas dado y descarga el Excel Concentrado. No toca
    el disco. Regresa una lista de dicts (uno por cobro)."""
    usuario = (os.environ.get("CARGOLINK_USUARIO") or "").strip()
    password = (os.environ.get("CARGOLINK_PASSWORD") or "").strip()
    if not usuario or not password:
        raise RuntimeError("Faltan las variables de entorno CARGOLINK_USUARIO / CARGOLINK_PASSWORD.")

    headers = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)"}
    sesion = requests.Session()
    r_login = sesion.post(CARGOLINK_LOGIN_URL, data={"usuario": usuario, "password": password}, headers=headers, timeout=60)
    if r_login.status_code != 200 or '"activo"' not in r_login.text:
        raise RuntimeError("No se pudo iniciar sesión en CargoLink.")

    r_pagina = sesion.get(
        "https://fwd.cargolink.mx/templates/reporteCobros/index20.php?m=48", headers=headers, timeout=60
    )
    match_token = re.search(r"token=([a-f0-9]{32}\d*)", r_pagina.text)
    if not match_token:
        raise RuntimeError("No se pudo obtener el token de sesión de Reporte de Cobros.")
    token = match_token.group(1)

    r_consulta = sesion.post(
        f"https://fwd.cargolink.mx/ws/cliente_conexion.php?token={token}&cat=api&fn=consultaCobrosClientes&limit=0",
        json={"filtros": {}, "filtros2": {"fechaini": fecha_ini, "fechafin": fecha_fin}},
        headers={"Content-Type": "application/json"},
        timeout=60,
    )
    if r_consulta.status_code != 200:
        raise RuntimeError("Error al consultar Reporte de Cobros en CargoLink.")
    where = r_consulta.json().get("where")
    if where is None:
        raise RuntimeError("CargoLink no regresó resultados para ese rango de fechas.")

    r_excel = sesion.get(
        "https://fwd.cargolink.mx/templates/reporteCobros/excelConcentrado.php",
        params={"filtros": where, "token": token},
        headers=headers,
        timeout=120,
    )
    if r_excel.status_code != 200 or len(r_excel.content) == 0:
        raise RuntimeError("Error al descargar el concentrado de cobros desde CargoLink.")

    def num(v):
        v = (v or "0").replace(",", "").replace("$", "").strip()
        try:
            return float(v)
        except ValueError:
            return 0.0

    def fecha(v):
        v = (v or "").strip()
        try:
            return datetime.strptime(v, "%d-%m-%Y").date()
        except ValueError:
            return None

    soup = BeautifulSoup(r_excel.content.decode("utf-8-sig", errors="replace"), "html.parser")
    tabla = soup.find("table")
    filas_html = tabla.find_all("tr") if tabla else []

    cobros = []
    header_visto = False
    for tr in filas_html:
        celdas = [c.get_text(strip=True) for c in tr.find_all(["th", "td"])]
        if not celdas:
            continue
        if celdas[0] == "Folio cobro":
            header_visto = True
            continue
        if not header_visto or len(celdas) < 18 or not celdas[2]:
            continue  # fila de título arriba de la tabla, o sin Referencia (nota/anotación, no un cobro real)
        cobros.append({
            "folio_cobro": celdas[0],
            "folio_factura": celdas[1],
            "referencia": celdas[2],
            "uuid": celdas[3],
            "tipo_docto": celdas[4],
            "tipo_referencia": celdas[5],
            "cliente": celdas[6],
            "fecha_factura": fecha(celdas[7]),
            "fecha_cobro": fecha(celdas[8]),
            "dias_diferencia": int(celdas[9]) if celdas[9].isdigit() else None,
            "fecha_timbre": celdas[10],
            "banco": celdas[11],
            "moneda": celdas[12],
            "subtotal": num(celdas[13]),
            "iva": num(celdas[14]),
            "descuento": num(celdas[15]),
            "retencion": num(celdas[16]),
            "total": num(celdas[17]),
        })

    return cobros


def descargar_antiguedad_saldos_cargolink():
    """Se conecta a CargoLink, consulta Ingresos → Antigüedad de saldos
    (m=63) y regresa el reporte de antigüedad de saldos: un renglón por
    cliente+moneda con los montos por rango de vencimiento (0-30, 31-60,
    61-90, 91-120, 121-150, 151-180, +181 días) y el detalle de facturas.
    No toca el disco."""
    usuario = (os.environ.get("CARGOLINK_USUARIO") or "").strip()
    password = (os.environ.get("CARGOLINK_PASSWORD") or "").strip()
    if not usuario or not password:
        raise RuntimeError("Faltan las variables de entorno CARGOLINK_USUARIO / CARGOLINK_PASSWORD.")

    headers = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)"}
    sesion = requests.Session()
    r_login = sesion.post(CARGOLINK_LOGIN_URL, data={"usuario": usuario, "password": password}, headers=headers, timeout=60)
    if r_login.status_code != 200 or '"activo"' not in r_login.text:
        raise RuntimeError("No se pudo iniciar sesión en CargoLink.")

    r_pagina = sesion.get(
        "https://fwd.cargolink.mx/templates/antiguedadSaldoIngreso/?m=63", headers=headers, timeout=60
    )
    match_token = re.search(r"token=([a-f0-9]{32}\d*)", r_pagina.text)
    if not match_token:
        raise RuntimeError("No se pudo obtener el token de sesión de Antigüedad de saldos.")
    token = match_token.group(1)

    r_consulta = sesion.post(
        f"https://fwd.cargolink.mx/ws/cliente_conexion.php?token={token}&cat=api4&fn=consultaAntiguedadSaldoIngresos",
        json={"filtros": {"Moneda": ""}},
        headers={"Content-Type": "application/json"},
        timeout=60,
    )
    if r_consulta.status_code != 200:
        raise RuntimeError("Error al consultar Antigüedad de saldos en CargoLink.")
    data = r_consulta.json()

    def num(v):
        try:
            return float(v)
        except (TypeError, ValueError):
            return 0.0

    buckets = ["porvencer", "0a30", "31a60", "61a90", "91a120", "121a150", "151a180", "mas181"]
    filas = []
    for cliente, monedas in (data.get("clientes") or {}).items():
        for moneda, d in monedas.items():
            fila = {"cliente": cliente, "moneda": moneda, "id_cliente": d.get("id_cliente")}
            for b in buckets:
                fila[b] = num(d.get(b))
            fila["total_vencido"] = num(d.get("total_vencido"))
            fila["total"] = num(d.get("total"))
            filas.append(fila)
    filas.sort(key=lambda f: f["total"], reverse=True)

    facturas = []
    for v in data.get("valores") or []:
        facturas.append({
            "id_factura": v.get("id_factura"),
            "booking": v.get("no_booking"),
            "cliente": v.get("cliente"),
            "vendedor": v.get("vendedorName"),
            "folio": v.get("folio"),
            "fecha_factura": v.get("fecha"),
            "vencimiento": v.get("vencimiento"),
            "dias_vencimiento": num(v.get("venc")) if v.get("venc") is not None else None,
            "moneda": v.get("Moneda"),
            "total": num(v.get("Total")),
            "dias_credito": int(num(v.get("dias_credito") or v.get("diasParaCredito"))),
            "demoras": (v.get("contieneDemoras") or "").upper() == "SI",
            "concepto": v.get("concepto"),
            "servicio": v.get("tabla"),
            # {"40 HC": "2"} / {"PALLETS": "1"}: cantidad y tipo de equipo del booking.
            "carga": {k: v2 for k, v2 in (v.get("datosBookingCargaContenedor") or {}).items() if k} if isinstance(v.get("datosBookingCargaContenedor"), dict) else {},
        })

    totales_moneda = {}
    for moneda, d in (data.get("totalPorMoneda") or {}).items():
        totales_moneda[moneda] = num(d.get("total"))

    return {"filas": filas, "facturas": facturas, "totales_moneda": totales_moneda, "buckets": buckets}


ANTIGUEDAD_EGRESOS_BUCKET_KEYS_API = {
    "venc_0": "por_vencer", "venc_0_7": "dias_0_7", "venc_8_14": "dias_8_14", "venc_15_21": "dias_15_21",
    "venc_22_28": "dias_22_28", "venc_29_35": "dias_29_35", "venc_36": "mas_36",
}


def descargar_antiguedad_saldos_egresos_cargolink():
    """Se conecta a CargoLink, entra a Egresos → Antigüedad de saldos (m=70)
    y consulta la misma API que usa esa pantalla para pintar la tabla en
    vivo (cat=apiLiquidacion&fn=consultaantiguedadProveedores).

    Se probó primero con el archivo que genera el botón "Exportar Excel"
    (excelAV2.php), pero Ramón detectó que sus montos no cuadraban contra
    lo que muestra la pantalla — el export trae el total ORIGINAL de la
    factura, sin descontar anticipos/pagos parciales ya aplicados, mientras
    que el campo "total_factura" de esta API sí es el saldo neto pendiente
    (el mismo que ve CargoLink en pantalla). Cada renglón trae además
    exactamente una de las claves "venc_0"/"venc_0_7"/.../"venc_36" — el
    bucket de antigüedad en el que CargoLink ya clasificó ese saldo — que
    se usa tal cual en vez de recalcularlo aquí.

    Regresa una lista de dicts, uno por factura. No toca la base de datos."""
    usuario = (os.environ.get("CARGOLINK_USUARIO") or "").strip()
    password = (os.environ.get("CARGOLINK_PASSWORD") or "").strip()
    if not usuario or not password:
        raise RuntimeError("Faltan las variables de entorno CARGOLINK_USUARIO / CARGOLINK_PASSWORD.")

    headers = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)"}
    sesion = requests.Session()
    r_login = sesion.post(CARGOLINK_LOGIN_URL, data={"usuario": usuario, "password": password}, headers=headers, timeout=60)
    if r_login.status_code != 200 or '"activo"' not in r_login.text:
        raise RuntimeError("No se pudo iniciar sesión en CargoLink.")

    r_pagina = sesion.get(f"{CARGOLINK_ANTIGUEDAD_EGRESOS_URL}?m=70", headers=headers, timeout=60)
    match_token = re.search(r"token=([a-f0-9]{32}\d*)", r_pagina.text)
    if not match_token:
        raise RuntimeError("No se pudo obtener el token de sesión de Antigüedad de saldos (Egresos).")
    token = match_token.group(1)

    r_consulta = sesion.get(
        f"https://fwd.cargolink.mx/ws/cliente_conexion.php?token={token}&cat=apiLiquidacion&fn=consultaantiguedadProveedores",
        headers=headers, timeout=120,
    )
    if r_consulta.status_code != 200:
        raise RuntimeError("Error al consultar Antigüedad de saldos (Egresos) en CargoLink.")
    data = r_consulta.json()

    # El export ("Exportar Excel" de esa misma pantalla) trae, cuando la
    # factura de proveedor está ligada a una factura de cliente concreta,
    # el nombre de ese cliente y si ya se le cobró (columnas Cliente/Factura
    # cliente/Moneda/Monto/Estatus) — datos que la API del grid no expone.
    # Se cruza por (proveedor, factura), que identifica la factura de forma
    # única dentro de cada proveedor.
    cobro_por_factura = {}
    try:
        r_excel = sesion.get(f"{CARGOLINK_ANTIGUEDAD_EGRESOS_URL}excelAV2.php?token={token}&por=", headers=headers, timeout=120)
        if r_excel.status_code == 200 and r_excel.content:
            soup_excel = BeautifulSoup(r_excel.content.decode("utf-8-sig", errors="replace"), "html.parser")
            header_map = None
            for tr in soup_excel.find_all("tr"):
                celdas = [c.get_text(strip=True) for c in tr.find_all(["th", "td"])]
                if not celdas:
                    continue
                if len(celdas) == 1 and celdas[0] in ("MXN", "USD", "EUR"):
                    header_map = None
                    continue
                if header_map is None:
                    header_map = {i: nombre for i, nombre in enumerate(celdas)} if "Folio" in celdas and "Proveedor" in celdas else "otro"
                    continue
                if header_map == "otro":
                    continue
                fila_excel = dict(zip(header_map.values(), celdas))
                clave = (fila_excel.get("Proveedor") or "", fila_excel.get("Factura") or "")
                if clave[1] and (fila_excel.get("Cliente") or fila_excel.get("Estatus")):
                    cobro_por_factura[clave] = {
                        "cliente": fila_excel.get("Cliente") or None,
                        "factura_cliente": fila_excel.get("Factura cliente") or None,
                        "estatus": fila_excel.get("Estatus") or None,
                        "monto_cobrar": fila_excel.get("Monto") or "",
                    }
    except (requests.RequestException, ValueError):
        pass  # el KPI de cobrado es informativo; si falla, se sigue con lo demás en 0/None

    def num(v):
        v = (v if v is not None else "0")
        if isinstance(v, str):
            v = v.replace(",", "").replace("$", "").strip()
        try:
            return float(v)
        except (TypeError, ValueError):
            return 0.0

    def fecha(v, formato):
        v = (v or "").strip()
        if not v:
            return None
        try:
            return datetime.strptime(v, formato).date()
        except ValueError:
            return None

    def fecha_hora(v):
        v = (v or "").strip()
        if not v:
            return None
        try:
            return datetime.strptime(v, "%Y-%m-%d %H:%M:%S")
        except ValueError:
            return None

    # "no_booking" (referencia de booking) es lo único que trae esta API para
    # ubicar el cliente final de la factura de proveedor — se resuelve contra
    # reporte_bookings, que ya tenemos importado, en vez de dejarlo vacío.
    db = get_db()
    cliente_por_booking = {
        r["referencia"]: r["cliente_servicio"]
        for r in db.execute("SELECT DISTINCT ON (referencia) referencia, cliente_servicio FROM reporte_bookings WHERE referencia IS NOT NULL")
    }
    db.close()

    facturas = []
    for v in data.get("valores") or []:
        proveedor = (v.get("proveedor") or "").strip()
        if not proveedor:
            continue

        bucket_col = None
        for clave_api, col in ANTIGUEDAD_EGRESOS_BUCKET_KEYS_API.items():
            if v.get(clave_api) not in (None, ""):
                bucket_col = col
                break

        fila = {b: 0.0 for b in ANTIGUEDAD_EGRESOS_BUCKETS}
        total = num(v.get("total_factura"))
        if bucket_col:
            fila[bucket_col] = total

        no_booking = (v.get("no_booking") or "").strip() or None
        factura = v.get("folio") or None
        cobro = cobro_por_factura.get((proveedor, factura or ""))
        facturas.append({
            "proveedor": proveedor,
            "id_proveedor": (v.get("id_proveedor") or "").strip() or None,
            "moneda": (v.get("Moneda") or "").strip() or "N/D",
            "cliente": (cobro or {}).get("cliente") or (cliente_por_booking.get(no_booking) if no_booking else None),
            "factura_cliente": (cobro or {}).get("factura_cliente"),
            "estatus": (cobro or {}).get("estatus"),
            "monto_cobrar": num((cobro or {}).get("monto_cobrar")),
            "fecha_recepcion": fecha_hora(v.get("recepcion")),
            "referencia_booking": no_booking,
            "fecha_factura": fecha(v.get("fecha"), "%Y-%m-%d"),
            "factura": factura,
            "vencimiento": fecha(v.get("vencimiento"), "%d-%m-%Y"),
            "profit": num(v.get("profit_final")),
            "monto_factura": num(v.get("Total")),
            "folio_anticipo": None,
            "fecha_anticipo": None,
            "monto_anticipo_aplicado": 0.0,
            "total": total,
            **fila,
        })

    return facturas


def actualizar_antiguedad_saldos_egresos():
    """Descarga Antigüedad de saldos (Egresos) de CargoLink y reemplaza por
    completo el contenido de antiguedad_saldos_egresos — se borra todo lo
    anterior y se inserta lo recién descargado, sin acumular histórico ni
    intentar hacer match con lo que ya había (mismo criterio que pidió
    Ramón: "borras la informacion actual y remplazas la misma"). Regresa la
    cantidad de facturas guardadas."""
    facturas = descargar_antiguedad_saldos_egresos_cargolink()

    columnas = [
        "proveedor", "id_proveedor", "moneda", "cliente", "factura_cliente", "estatus", "monto_cobrar", "fecha_recepcion",
        "referencia_booking", "fecha_factura", "factura", "vencimiento", "profit", "monto_factura",
        "folio_anticipo", "fecha_anticipo", "monto_anticipo_aplicado",
        "por_vencer", "dias_0_7", "dias_8_14", "dias_15_21", "dias_22_28", "dias_29_35", "mas_36", "total",
    ]
    TAMANO_LOTE = 500

    db = get_db()
    cur = db.cursor()
    cur.execute("DELETE FROM antiguedad_saldos_egresos")
    for inicio in range(0, len(facturas), TAMANO_LOTE):
        lote = facturas[inicio:inicio + TAMANO_LOTE]
        placeholders = ", ".join(["(" + ", ".join(["%s"] * len(columnas)) + ")"] * len(lote))
        valores = [f[c] for f in lote for c in columnas]
        cur.execute(
            f"INSERT INTO antiguedad_saldos_egresos ({', '.join(columnas)}) VALUES {placeholders}",
            valores,
        )
    db.commit()
    db.close()
    return len(facturas)


def actualizar_antiguedad_saldos_ingresos_detalle():
    """Descarga Ingresos → Antigüedad de saldos de CargoLink (lo que deben
    los clientes a AV2) y reemplaza por completo antiguedad_saldos_ingresos
    — mismo criterio de borrar-y-reemplazar que Egresos. Se usa solo para
    complementar el detalle de Egresos por cliente: bookings donde el
    proveedor ya está pagado (por eso ya no aparecen en Egresos) pero el
    cliente todavía no le paga a AV2. Regresa la cantidad de facturas
    guardadas."""
    reporte = descargar_antiguedad_saldos_cargolink()
    facturas = reporte["facturas"]

    columnas = ["cliente", "booking", "folio", "fecha_factura", "vencimiento", "dias_vencimiento", "moneda", "total"]
    TAMANO_LOTE = 500

    db = get_db()
    cur = db.cursor()
    cur.execute("DELETE FROM antiguedad_saldos_ingresos")
    for inicio in range(0, len(facturas), TAMANO_LOTE):
        lote = facturas[inicio:inicio + TAMANO_LOTE]
        placeholders = ", ".join(["(" + ", ".join(["%s"] * len(columnas)) + ")"] * len(lote))
        valores = [f[c] for f in lote for c in columnas]
        cur.execute(
            f"INSERT INTO antiguedad_saldos_ingresos ({', '.join(columnas)}) VALUES {placeholders}",
            valores,
        )
    db.commit()
    db.close()
    return len(facturas)


def normalizar_lista_correos(texto):
    """'a@x.com; b@y.com ,, c@z.com' -> ['a@x.com', 'b@y.com', 'c@z.com'] —
    permite capturar varios correos para un mismo cliente separándolos con
    coma o punto y coma."""
    return [c.strip() for c in re.split(r"[,;]", texto or "") if c.strip()]


def obtener_contactos_por_cliente():
    """{id_cliente: (nombre, [correos])} desde el catálogo propio Clientes por
    Pagar (Catálogos → Clientes por Pagar) — NO desde el CRM ni desde
    CargoLink. El id_cliente es el mismo identificador que usa CargoLink
    en Antigüedad de Saldos, así que el cruce es exacto (nada de emparejar
    nombres truncados). El campo correo admite varias direcciones separadas
    por coma o punto y coma (p.ej. cobranza + un contacto adicional)."""
    db = get_db()
    filas = db.execute(
        "SELECT id_cliente, nombre, correo FROM catalogo_clientes_por_pagar WHERE correo IS NOT NULL AND correo <> ''"
    ).fetchall()
    db.close()
    resultado = {}
    for f in filas:
        correos = normalizar_lista_correos(f["correo"])
        if correos:
            resultado[f["id_cliente"]] = (f["nombre"], correos)
    return resultado


def enviar_correo_smtp(destinatario, asunto, cuerpo_html, adjuntos=None, cc=None, remitente=None):
    """Envía un correo HTML. Si existe RESEND_API_KEY se usa Resend (API
    HTTPS, sin necesidad de verificar dominio propio — funciona de
    inmediato con su remitente de pruebas onboarding@resend.dev);
    si no, se usa SMTP con las credenciales en variables de entorno
    (SMTP_HOST, SMTP_PORT, SMTP_USUARIO, SMTP_PASSWORD, y opcionalmente
    SMTP_FROM si el remitente es distinto del usuario).
    adjuntos: lista opcional de (nombre_archivo, bytes_pdf) a adjuntar.
    cc: lista opcional de correos en copia (mismo mensaje para todos).
    remitente: (correo, nombre) opcional para usar otro "De:"; si el
    proveedor lo rechaza (dominio sin verificar) se reintenta con el de siempre."""
    if remitente:
        try:
            return _enviar_correo(destinatario, asunto, cuerpo_html, adjuntos, cc, remitente)
        except RuntimeError:
            app.logger.exception("El proveedor rechazó el remitente %s; se reintenta con el predeterminado", remitente[0])
    return _enviar_correo(destinatario, asunto, cuerpo_html, adjuntos, cc, None)


def _enviar_correo(destinatario, asunto, cuerpo_html, adjuntos, cc, remitente_propio):
    cc = [c for c in (cc or []) if c]
    resend_api_key = (os.environ.get("RESEND_API_KEY") or "").strip()
    if resend_api_key:
        remitente_resend = (os.environ.get("RESEND_FROM") or "onboarding@resend.dev").strip()
        if remitente_propio:
            remitente_resend = f"{remitente_propio[1]} <{remitente_propio[0]}>"
        payload = {
            "from": remitente_resend,
            "to": [destinatario],
            "subject": asunto,
            "html": cuerpo_html,
        }
        if cc:
            payload["cc"] = cc
        if adjuntos:
            payload["attachments"] = [
                {"filename": nombre_archivo, "content": base64.b64encode(contenido).decode("ascii")}
                for nombre_archivo, contenido in adjuntos
            ]
        resp = requests.post(
            "https://api.resend.com/emails",
            headers={"Authorization": f"Bearer {resend_api_key}", "Content-Type": "application/json"},
            data=json.dumps(payload),
            timeout=30,
        )
        if resp.status_code >= 300:
            raise RuntimeError(f"Resend respondió {resp.status_code}: {resp.text}")
        return

    host = (os.environ.get("SMTP_HOST") or "").strip()
    puerto = (os.environ.get("SMTP_PORT") or "").strip()
    usuario = (os.environ.get("SMTP_USUARIO") or "").strip()
    password = (os.environ.get("SMTP_PASSWORD") or "").strip()
    remitente = (os.environ.get("SMTP_FROM") or usuario).strip()
    if not host or not puerto or not usuario or not password:
        raise RuntimeError(
            "Faltan las variables de entorno SMTP_HOST / SMTP_PORT / SMTP_USUARIO / SMTP_PASSWORD para enviar correos."
        )

    if "sendgrid" in host.lower():
        # En Vercel las conexiones SMTP crudas (puerto 587/465) fallan de forma
        # intermitente con errores de socket (p. ej. "Device or resource busy")
        # por las restricciones del entorno serverless. SendGrid ofrece una API
        # HTTPS equivalente que evita abrir sockets TCP directos.
        personalizacion = {"to": [{"email": destinatario}]}
        if cc:
            personalizacion["cc"] = [{"email": c} for c in cc]
        payload = {
            "personalizations": [personalizacion],
            "from": {"email": remitente_propio[0], "name": remitente_propio[1]} if remitente_propio else {"email": remitente},
            "subject": asunto,
            "content": [
                {"type": "text/plain", "value": "Este correo requiere un cliente de correo compatible con HTML."},
                {"type": "text/html", "value": cuerpo_html},
            ],
        }
        if adjuntos:
            payload["attachments"] = [
                {
                    "content": base64.b64encode(contenido).decode("ascii"),
                    "filename": nombre_archivo,
                    "type": "application/pdf",
                    "disposition": "attachment",
                }
                for nombre_archivo, contenido in adjuntos
            ]
        resp = requests.post(
            "https://api.sendgrid.com/v3/mail/send",
            headers={"Authorization": f"Bearer {password}", "Content-Type": "application/json"},
            data=json.dumps(payload),
            timeout=30,
        )
        if resp.status_code >= 300:
            raise RuntimeError(f"SendGrid respondió {resp.status_code}: {resp.text}")
        return

    msg = EmailMessage()
    msg["Subject"] = asunto
    msg["From"] = f"{remitente_propio[1]} <{remitente_propio[0]}>" if remitente_propio else remitente
    msg["To"] = destinatario
    if cc:
        msg["Cc"] = ", ".join(cc)
    msg.set_content("Este correo requiere un cliente de correo compatible con HTML.")
    msg.add_alternative(cuerpo_html, subtype="html")
    for nombre_archivo, contenido in (adjuntos or []):
        msg.add_attachment(contenido, maintype="application", subtype="pdf", filename=nombre_archivo)

    puerto = int(puerto)
    if puerto == 465:
        with smtplib.SMTP_SSL(host, puerto, timeout=30) as smtp:
            smtp.login(usuario, password)
            smtp.send_message(msg)
    else:
        # Office 365 y la mayoría de proveedores usan 587 con STARTTLS.
        with smtplib.SMTP(host, puerto, timeout=30) as smtp:
            smtp.starttls()
            smtp.login(usuario, password)
            smtp.send_message(msg)


def construir_datos_dashboard(plazas_permitidas=None, vendedor_forzado=None, vendedores_permitidos=None):
    db = get_db()
    meta = db.execute(
        "SELECT fecha_inicio, fecha_fin, generado_en FROM reporte_generaciones ORDER BY generado_en DESC LIMIT 1"
    ).fetchone()
    if meta is None:
        db.close()
        return None

    catalogo_vendedor = {}
    for r in db.execute("SELECT vendedor, plaza, ocultar_detalle FROM catalogo_vendedores"):
        catalogo_vendedor[normalizar(r["vendedor"])] = {
            "plaza": r["plaza"],
            "nombre": r["vendedor"],
            "ocultar_detalle": r["ocultar_detalle"],
        }

    catalogo_desarrollador = {}
    for r in db.execute("SELECT desarrollador, plaza FROM catalogo_desarrolladores"):
        catalogo_desarrollador[normalizar(r["desarrollador"])] = {"plaza": r["plaza"], "nombre": r["desarrollador"]}

    presupuesto_por_mes_vendedor = {}
    for r in db.execute("SELECT mes, vendedor, presupuesto FROM catalogo_presupuesto WHERE vendedor IS NOT NULL"):
        clave = (r["mes"], normalizar(r["vendedor"]))
        presupuesto_por_mes_vendedor[clave] = presupuesto_por_mes_vendedor.get(clave, 0.0) + float(r["presupuesto"])

    presupuesto_por_mes_desarrollador = {}
    for r in db.execute("SELECT mes, desarrollador, presupuesto FROM catalogo_presupuesto WHERE desarrollador IS NOT NULL"):
        clave = (r["mes"], normalizar(r["desarrollador"]))
        presupuesto_por_mes_desarrollador[clave] = presupuesto_por_mes_desarrollador.get(clave, 0.0) + float(r["presupuesto"])

    bookings = db.execute(
        "SELECT mes, vendedor, referencia, fecha, ejecutivo, venta_por, cliente_servicio, venta, profit, margen "
        "FROM reporte_bookings"
    ).fetchall()
    db.close()

    agregados = {}
    agregados_desarrollador = {}
    detalle = []
    vendedor_forzado_norm = normalizar(vendedor_forzado) if vendedor_forzado else None
    vendedores_permitidos_norm = {normalizar(v) for v in vendedores_permitidos} if vendedores_permitidos is not None else None
    for r in bookings:
        vkey = normalizar(r["vendedor"])
        cat = catalogo_vendedor.get(vkey)
        plaza_vendedor = cat["plaza"] if cat else "#N/D"
        vendedor_permitido = (
            (plazas_permitidas is None or plaza_vendedor in plazas_permitidas)
            and (vendedor_forzado_norm is None or vkey == vendedor_forzado_norm)
            and (vendedores_permitidos_norm is None or vkey in vendedores_permitidos_norm)
        )

        dkey = normalizar(r["ejecutivo"]) if r["ejecutivo"] else None

        if vendedor_permitido:
            clave = (r["mes"], vkey)
            agg = agregados.setdefault(clave, {"cant_book": 0, "venta": 0.0, "profit": 0.0})
            agg["cant_book"] += 1
            agg["venta"] += float(r["venta"])
            agg["profit"] += float(r["profit"])

        if dkey and vendedor_permitido:
            agg_d = agregados_desarrollador.setdefault((r["mes"], dkey), {"cant_book": 0, "venta": 0.0, "profit": 0.0})
            agg_d["cant_book"] += 1
            agg_d["venta"] += float(r["venta"])
            agg_d["profit"] += float(r["profit"])

        nombre_canonico = cat["nombre"] if cat else r["vendedor"]
        # Los totales (agregados/filas de arriba) siempre incluyen a todos los
        # vendedores; solo el detalle a nivel booking se omite para quien
        # tenga marcado "ocultar_detalle" en su catálogo. El criterio
        # mandatorio de plaza es el vendedor: que el desarrollador/customer
        # esté catalogado en una plaza permitida NO basta para mostrar la
        # venta si el vendedor que la vendió es de otra plaza.
        if vendedor_permitido and not (cat and cat["ocultar_detalle"]):
            detalle.append({
                "mes": r["mes"],
                "vendedor": nombre_canonico,
                "referencia": r["referencia"] or "",
                "fecha": r["fecha"].strftime("%Y-%m-%d %H:%M") if r["fecha"] else "",
                "ejecutivo": r["ejecutivo"] or "",
                "venta_por": r["venta_por"] or "",
                "cliente_servicio": r["cliente_servicio"] or "",
                "venta": round(float(r["venta"]), 2),
                "profit": round(float(r["profit"]), 2),
                "margen": round(float(r["margen"]), 4),
            })

    for clave in presupuesto_por_mes_vendedor:
        _, vkey = clave
        cat = catalogo_vendedor.get(vkey)
        plaza = cat["plaza"] if cat else "#N/D"
        if (plazas_permitidas is None or plaza in plazas_permitidas) and (vendedor_forzado_norm is None or vkey == vendedor_forzado_norm):
            agregados.setdefault(clave, {"cant_book": 0, "venta": 0.0, "profit": 0.0})
    # El presupuesto de un desarrollador no es de un vendedor en particular
    # (agrega a todos los que le vendieron); con "solo su información"
    # activo no se rellena de más, para no mostrar la meta de un mercado
    # completo a alguien que solo debe ver lo suyo.
    if vendedor_forzado_norm is None:
        for clave in presupuesto_por_mes_desarrollador:
            _, dkey = clave
            cat = catalogo_desarrollador.get(dkey)
            plaza = cat["plaza"] if cat else "#N/D"
            if plazas_permitidas is None or plaza in plazas_permitidas:
                agregados_desarrollador.setdefault(clave, {"cant_book": 0, "venta": 0.0, "profit": 0.0})

    filas = []
    for (mes, vkey), agg in agregados.items():
        cat = catalogo_vendedor.get(vkey)
        plaza = cat["plaza"] if cat else "#N/D"
        nombre = cat["nombre"] if cat else vkey
        ppto = presupuesto_por_mes_vendedor.get((mes, vkey), 0.0)
        filas.append({
            "mes": mes,
            "vendedor": nombre,
            "plaza": plaza,
            "cant_book": agg["cant_book"],
            "venta": round(agg["venta"], 2),
            "profit": round(agg["profit"], 2),
            "ppto": round(ppto, 2),
        })

    filas_desarrolladores = []
    for (mes, dkey), agg in agregados_desarrollador.items():
        cat = catalogo_desarrollador.get(dkey)
        plaza = cat["plaza"] if cat else "#N/D"
        nombre = cat["nombre"] if cat else dkey
        ppto = presupuesto_por_mes_desarrollador.get((mes, dkey), 0.0)
        filas_desarrolladores.append({
            "mes": mes,
            "desarrollador": nombre,
            "plaza": plaza,
            "cant_book": agg["cant_book"],
            "venta": round(agg["venta"], 2),
            "profit": round(agg["profit"], 2),
            "ppto": round(ppto, 2),
        })

    todos_los_meses = sorted(set(f["mes"] for f in filas) | set(f["mes"] for f in filas_desarrolladores))
    mes_actual = datetime.now(TZ_LOCAL).strftime("%Y-%m")
    if mes_actual not in todos_los_meses:
        todos_los_meses.append(mes_actual)
        todos_los_meses.sort()

    return {
        "archivo": f"Reporte {meta['fecha_inicio']} al {meta['fecha_fin']}",
        "generado_en": meta["generado_en"].astimezone(TZ_LOCAL).strftime("%d/%m/%Y %H:%M"),
        "filas": filas,
        "filas_desarrolladores": filas_desarrolladores,
        "detalle": detalle,
        "meses": todos_los_meses,
        "mes_actual": mes_actual,
        "plazas": sorted(set(f["plaza"] for f in filas)),
        "vendedores": sorted(set(f["vendedor"] for f in filas)),
        "desarrolladores": sorted(set(f["desarrollador"] for f in filas_desarrolladores)),
    }


def construir_datos_venta_diaria(plazas_permitidas=None, vendedor_forzado=None, vendedores_permitidos=None):
    """Igual que construir_datos_dashboard, pero agrupado por día calendario
    en vez de por mes. El catálogo de Presupuesto solo captura montos
    mensuales (no existe un presupuesto diario capturado), así que el Ppto
    de cada fila es el presupuesto del mes de ese vendedor prorrateado entre
    los días de ese mes."""
    db = get_db()
    meta = db.execute(
        "SELECT fecha_inicio, fecha_fin, generado_en FROM reporte_generaciones ORDER BY generado_en DESC LIMIT 1"
    ).fetchone()
    if meta is None:
        db.close()
        return None

    catalogo_vendedor = {}
    for r in db.execute("SELECT vendedor, plaza, ocultar_detalle FROM catalogo_vendedores"):
        catalogo_vendedor[normalizar(r["vendedor"])] = {
            "plaza": r["plaza"],
            "nombre": r["vendedor"],
            "ocultar_detalle": r["ocultar_detalle"],
        }

    catalogo_desarrollador = {}
    for r in db.execute("SELECT desarrollador, plaza FROM catalogo_desarrolladores"):
        catalogo_desarrollador[normalizar(r["desarrollador"])] = {"plaza": r["plaza"], "nombre": r["desarrollador"]}

    presupuesto_por_mes_vendedor = {}
    for r in db.execute("SELECT mes, vendedor, presupuesto FROM catalogo_presupuesto WHERE vendedor IS NOT NULL"):
        clave = (r["mes"], normalizar(r["vendedor"]))
        presupuesto_por_mes_vendedor[clave] = presupuesto_por_mes_vendedor.get(clave, 0.0) + float(r["presupuesto"])

    presupuesto_por_mes_desarrollador = {}
    for r in db.execute("SELECT mes, desarrollador, presupuesto FROM catalogo_presupuesto WHERE desarrollador IS NOT NULL"):
        clave = (r["mes"], normalizar(r["desarrollador"]))
        presupuesto_por_mes_desarrollador[clave] = presupuesto_por_mes_desarrollador.get(clave, 0.0) + float(r["presupuesto"])

    def ppto_diario(mes, monto_mensual):
        anio, m = (int(x) for x in mes.split("-"))
        return monto_mensual / calendar.monthrange(anio, m)[1]

    bookings = db.execute(
        "SELECT mes, vendedor, referencia, fecha, ejecutivo, venta_por, cliente_servicio, venta, profit, margen "
        "FROM reporte_bookings"
    ).fetchall()
    db.close()

    agregados = {}
    agregados_desarrollador = {}
    detalle = []
    vendedor_forzado_norm = normalizar(vendedor_forzado) if vendedor_forzado else None
    vendedores_permitidos_norm = {normalizar(v) for v in vendedores_permitidos} if vendedores_permitidos is not None else None
    for r in bookings:
        if r["fecha"] is None:
            continue
        dia = r["fecha"].astimezone(TZ_LOCAL).strftime("%Y-%m-%d")
        vkey = normalizar(r["vendedor"])
        cat = catalogo_vendedor.get(vkey)
        plaza_vendedor = cat["plaza"] if cat else "#N/D"
        vendedor_permitido = (
            (plazas_permitidas is None or plaza_vendedor in plazas_permitidas)
            and (vendedor_forzado_norm is None or vkey == vendedor_forzado_norm)
            and (vendedores_permitidos_norm is None or vkey in vendedores_permitidos_norm)
        )

        dkey = normalizar(r["ejecutivo"]) if r["ejecutivo"] else None

        if vendedor_permitido:
            clave = (dia, vkey)
            agg = agregados.setdefault(clave, {"cant_book": 0, "venta": 0.0, "profit": 0.0, "mes": r["mes"]})
            agg["cant_book"] += 1
            agg["venta"] += float(r["venta"])
            agg["profit"] += float(r["profit"])

        if dkey and vendedor_permitido:
            agg_d = agregados_desarrollador.setdefault(
                (dia, dkey), {"cant_book": 0, "venta": 0.0, "profit": 0.0, "mes": r["mes"]}
            )
            agg_d["cant_book"] += 1
            agg_d["venta"] += float(r["venta"])
            agg_d["profit"] += float(r["profit"])

        nombre_canonico = cat["nombre"] if cat else r["vendedor"]
        if vendedor_permitido and not (cat and cat["ocultar_detalle"]):
            detalle.append({
                "dia": dia,
                "vendedor": nombre_canonico,
                "referencia": r["referencia"] or "",
                "fecha": r["fecha"].astimezone(TZ_LOCAL).strftime("%Y-%m-%d %H:%M"),
                "ejecutivo": r["ejecutivo"] or "",
                "venta_por": r["venta_por"] or "",
                "cliente_servicio": r["cliente_servicio"] or "",
                "venta": round(float(r["venta"]), 2),
                "profit": round(float(r["profit"]), 2),
                "margen": round(float(r["margen"]), 4),
            })

    filas = []
    for (dia, vkey), agg in agregados.items():
        cat = catalogo_vendedor.get(vkey)
        plaza = cat["plaza"] if cat else "#N/D"
        nombre = cat["nombre"] if cat else vkey
        ppto_mensual = presupuesto_por_mes_vendedor.get((agg["mes"], vkey), 0.0)
        filas.append({
            "dia": dia,
            "vendedor": nombre,
            "plaza": plaza,
            "cant_book": agg["cant_book"],
            "venta": round(agg["venta"], 2),
            "profit": round(agg["profit"], 2),
            "ppto": round(ppto_diario(agg["mes"], ppto_mensual), 2),
        })

    filas_desarrolladores = []
    for (dia, dkey), agg in agregados_desarrollador.items():
        cat = catalogo_desarrollador.get(dkey)
        plaza = cat["plaza"] if cat else "#N/D"
        nombre = cat["nombre"] if cat else dkey
        ppto_mensual = presupuesto_por_mes_desarrollador.get((agg["mes"], dkey), 0.0)
        filas_desarrolladores.append({
            "dia": dia,
            "desarrollador": nombre,
            "plaza": plaza,
            "cant_book": agg["cant_book"],
            "venta": round(agg["venta"], 2),
            "profit": round(agg["profit"], 2),
            "ppto": round(ppto_diario(agg["mes"], ppto_mensual), 2),
        })

    hoy = datetime.now(TZ_LOCAL).date()
    dias_en_mes = calendar.monthrange(hoy.year, hoy.month)[1]

    return {
        "archivo": f"Reporte {meta['fecha_inicio']} al {meta['fecha_fin']}",
        "generado_en": meta["generado_en"].astimezone(TZ_LOCAL).strftime("%d/%m/%Y %H:%M"),
        "filas": filas,
        "filas_desarrolladores": filas_desarrolladores,
        "detalle": detalle,
        "dia_actual": hoy.strftime("%Y-%m-%d"),
        "dia_min": hoy.replace(day=1).strftime("%Y-%m-%d"),
        "dia_max": hoy.replace(day=dias_en_mes).strftime("%Y-%m-%d"),
        "plazas": sorted(set(f["plaza"] for f in filas)),
        "vendedores": sorted(set(f["vendedor"] for f in filas)),
        "desarrolladores": sorted(set(f["desarrollador"] for f in filas_desarrolladores)),
    }


def init_db_si_cambio():
    """Corre init_db() solo si su código cambió desde la última vez que se
    aplicó. Antes corría completo (más de 100 instrucciones, ~7 s) en cada
    arranque en frío de Vercel, y dos arranques simultáneos se bloqueaban
    entre sí (deadlock). La firma es un hash del código de init_db, así que
    cualquier migración nueva se aplica sola en el siguiente arranque; el
    candado transaccional evita que dos procesos la apliquen a la vez."""
    firma = hashlib.sha256(inspect.getsource(init_db).encode()).hexdigest()[:16]
    db = get_db()
    try:
        db.execute("""
            CREATE TABLE IF NOT EXISTS app_esquema_version (
                id int primary key, firma text not null, aplicado_en timestamptz not null default now()
            )
        """)
        db.commit()
        fila = db.execute("SELECT firma FROM app_esquema_version WHERE id = 1").fetchone()
        if fila and fila["firma"] == firma:
            db.rollback()
            return
        if not db.execute("SELECT pg_try_advisory_xact_lock(hashtext('init_db')) AS ok").fetchone()["ok"]:
            db.rollback()
            return  # otro arranque la está aplicando
        fila = db.execute("SELECT firma FROM app_esquema_version WHERE id = 1").fetchone()
        if fila and fila["firma"] == firma:
            db.rollback()
            return
        init_db()
        db.execute("""
            INSERT INTO app_esquema_version (id, firma) VALUES (1, %s)
            ON CONFLICT (id) DO UPDATE SET firma = EXCLUDED.firma, aplicado_en = now()
        """, (firma,))
        db.commit()
    finally:
        db.close()


try:
    init_db_si_cambio()
except Exception as e:
    print(f"Aviso: no se pudo inicializar la base de datos al arrancar ({e}).")

app = Flask(__name__)
app.secret_key = get_secret_key()

# Logo de AV2 (static/logo_av2.png) embebido como data URI para el encabezado
# común de todos los PDF (templates/_encabezado_pdf.html): así xhtml2pdf no
# depende de servir archivos estáticos.
try:
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "logo_av2.png"), "rb") as _logo:
        app.jinja_env.globals["logo_av2_data_uri"] = "data:image/png;base64," + base64.b64encode(_logo.read()).decode("ascii")
except OSError:
    app.jinja_env.globals["logo_av2_data_uri"] = ""

# Logo de SYSMON (static/sysmon.png), pequeño en todos los PDF: va en el
# encabezado común (templates/_encabezado_pdf.html), embebido igual que el de AV2.
try:
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "sysmon.png"), "rb") as _logo:
        app.jinja_env.globals["logo_sysmon_data_uri"] = "data:image/png;base64," + base64.b64encode(_logo.read()).decode("ascii")
except OSError:
    app.jinja_env.globals["logo_sysmon_data_uri"] = ""

# Y en todas las pantallas: fijo abajo a la derecha, sin estorbar los clics.
LOGO_SYSMON_HTML = (
    '<img src="/static/sysmon.svg" alt="SYSMON" style="position:fixed;right:12px;bottom:8px;height:20px;width:auto;'
    'padding:2px 4px;background:rgba(255,255,255,.9);border:1px solid #facc15;border-radius:4px;'
    'box-shadow:0 1px 2px rgba(0,0,0,.12);pointer-events:none;z-index:9999">'
).encode()

# EN_VERCEL: solo exigimos cookies "Secure" en producción (HTTPS). En local
# (HTTP en 127.0.0.1) exigirlo rompería el login, porque el navegador nunca
# manda una cookie Secure sobre una conexión sin TLS.
EN_VERCEL = bool(os.environ.get("VERCEL"))
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=EN_VERCEL,
    # Fuerza un re-login cada 12h: sin esto, una sesión podía quedar abierta
    # indefinidamente (nunca vencía sola) y los permisos que trae la sesión
    # (es_admin, puede_ver_crm, ...) nunca se refrescaban aunque un admin
    # se los quitara a alguien en Catálogos → Accesos.
    PERMANENT_SESSION_LIFETIME=timedelta(hours=12),
    # Sin esto, Flask-WTF vence el token CSRF a la hora (su default) aunque
    # la sesión siga viva 12h — rompería formularios largos (como Nueva
    # cotización) si alguien tarda más de una hora en llenarlos.
    WTF_CSRF_TIME_LIMIT=None,
)

csrf = CSRFProtect(app)


@app.after_request
def agregar_cabeceras_seguridad(resp):
    # El PDF de Pricing y el detalle/edición de cotización (modal de la
    # lista de Cotizaciones, y "Editar" navegando dentro de ese mismo
    # iframe) se embeben en un <iframe> propio, mismo origen;
    # frame-ancestors 'none' bloqueaba esos iframes igual que uno externo,
    # dejando el visor/modal en blanco. Los formularios de "Solicitar
    # información a Pricing" (Marítimo/Aéreo y Terrestre Internacional) se
    # abren con un link normal desde dentro de ese mismo iframe (Editar →
    # Solicitar), así que también necesitan la cabecera permisiva o el
    # iframe se queda en blanco al navegar a ellos.
    if request.endpoint in (
        "pricing_pdf", "crm_cotizacion_detalle", "crm_cotizacion_editar",
        "crm_solicitud_maritimo_nueva", "crm_solicitud_transporte_terrestre_nueva",
        "crm_solicitud_transporte_nacional_nueva",
        # Los visores de PDF (pantalla "ver") embeben el PDF en un <iframe>
        # propio; sin esto el navegador lo bloquea y el visor sale en blanco.
        "transporte_terrestre_pdf", "transporte_nacional_pdf", "crm_cotizacion_pdf",
        "transporte_nacional_reenviar", "crm_contacto_nuevo",
        # Visor de recibos de pago (Administración) y comprobante de CargoLink.
        "administracion_recibos_pago_archivo", "administracion_recibos_pago_comprobante_cargolink",
    ):
        resp.headers["X-Frame-Options"] = "SAMEORIGIN"
        resp.headers["Content-Security-Policy"] = "frame-ancestors 'self'"
    else:
        resp.headers["X-Frame-Options"] = "DENY"
        resp.headers["Content-Security-Policy"] = "frame-ancestors 'none'"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    if resp.mimetype == "text/html" and not resp.direct_passthrough and resp.status_code < 400:
        cuerpo = resp.get_data()
        i = cuerpo.rfind(b"</body>")
        if i != -1:
            resp.set_data(cuerpo[:i] + LOGO_SYSMON_HTML + cuerpo[i:])
    return resp


IMPORTACIONES_URL = (os.environ.get("IMPORTACIONES_URL") or "http://localhost:3001").strip()
SSO_SHARED_SECRET = (os.environ.get("SSO_SHARED_SECRET") or "").strip()
SSO_TOKEN_TTL_SEGUNDOS = 60


@app.context_processor
def inject_importaciones_url():
    return {"importaciones_url": IMPORTACIONES_URL}


def formatear_ultima_actividad(booking_ts, cotizacion_fecha):
    """Combina el booking más reciente (timestamptz, se convierte a hora de
    Ciudad de México) y la cotización más reciente (solo fecha, sin hora
    real capturada) de un cliente, y regresa un texto con lo más reciente
    de los dos. None si no hay ninguna actividad."""
    candidatos = []
    if booking_ts:
        candidatos.append(("booking", booking_ts))
    if cotizacion_fecha:
        candidatos.append(("cotizacion", cotizacion_fecha))
    if not candidatos:
        return None
    tipo, valor = max(
        candidatos,
        key=lambda item: item[1].astimezone(TZ_LOCAL).date() if item[0] == "booking" else item[1],
    )
    if tipo == "booking":
        return valor.astimezone(TZ_LOCAL).strftime("%Y-%m-%d %H:%M")
    return valor.strftime("%Y-%m-%d")


def formatear_duracion(delta):
    """Formatea un timedelta como "2d 3h", "5h 20min" o "12min" — lo que
    tardó Pricing en contestar una solicitud, en la unidad más legible."""
    total_min = int(delta.total_seconds() // 60)
    if total_min < 0:
        total_min = 0
    dias, resto_min = divmod(total_min, 24 * 60)
    horas, minutos = divmod(resto_min, 60)
    if dias:
        return f"{dias}d {horas}h"
    if horas:
        return f"{horas}h {minutos}min"
    return f"{minutos}min"


# Clase CSS del badge de estado de una solicitud (Pricing / Terrestre /
# Nacional). Los estados de Terrestre Internacional usan los mismos colores
# que los equivalentes de siempre.
CLASE_ESTADO_SOLICITUD = {
    "por cotizar": "solicitud", "cotización en curso": "en-proceso", "cotizada": "cotizado",
    "información faltante": "faltante", "información pendiente": "faltante",
}


@app.template_filter("clase_estado")
def clase_estado(estado):
    texto = (estado or "").strip().lower()
    return CLASE_ESTADO_SOLICITUD.get(texto, texto.replace(" ", "-"))


@app.template_filter("hora_mx")
def hora_mx(valor, formato="%Y-%m-%d %H:%M"):
    """Formatea un datetime (con tz, típicamente UTC desde Postgres) en la
    hora de Ciudad de México en vez de la hora cruda de la base de datos."""
    if not valor:
        return ""
    return valor.astimezone(TZ_LOCAL).strftime(formato)


@app.template_filter("fecha_cargolink")
def fecha_cargolink(valor, con_hora=False):
    """'2026-11-05 13:50:25' de CargoLink (ya viene en hora del centro de
    México) → '05/11/2026' o '05/11/2026 13:50'."""
    texto = str(valor or "")
    try:
        dt = datetime.strptime(texto[:16] if len(texto) >= 16 else texto[:10], "%Y-%m-%d %H:%M" if len(texto) >= 16 else "%Y-%m-%d")
    except ValueError:
        return texto
    return dt.strftime("%d/%m/%Y %H:%M" if con_hora and len(texto) >= 16 else "%d/%m/%Y")


@app.template_filter("nombre_usuario")
def nombre_usuario(correo):
    """Correo de un usuario -> su nombre en el sistema (vendedor asociado,
    desarrollador asociado, firma o, si no hay, el que sale del correo).
    Ej.: angelica.coronado@av2logistics.com -> "Melisa Coronado". Se arma una
    vez por petición."""
    if not correo or "@" not in str(correo):
        return correo or ""
    mapa = getattr(g, "_nombres_usuarios", None)
    if mapa is None:
        mapa = {}
        try:
            db = get_db()
            for r in db.execute("""
                SELECT lower(u.email) AS email, p.vendedor_asociado, p.desarrollador_asociado, f.nombre_firma
                FROM auth.users u
                LEFT JOIN app_user_permissions p ON p.user_id = u.id
                LEFT JOIN crm_firmas f ON f.user_id = u.id
            """):
                nombre = r["vendedor_asociado"] or r["desarrollador_asociado"] or quitar_titulo(r["nombre_firma"])
                if nombre:
                    mapa[r["email"]] = nombre.strip().title() if nombre.isupper() else nombre.strip()
            db.close()
        except Exception:
            app.logger.exception("No se pudo armar el mapa de nombres de usuario")
        g._nombres_usuarios = mapa
    correo = str(correo).strip().lower()
    return mapa.get(correo) or nombre_desde_correo(correo)


@app.template_filter("nl2br")
def nl2br(texto):
    """Convierte saltos de línea en <br>, escapando el resto del texto.
    xhtml2pdf respeta <br> de forma confiable; CSS white-space:pre-line no."""
    if not texto:
        return ""
    return Markup("<br>").join(escape(linea) for linea in str(texto).splitlines())


def registrar_ingreso():
    """Guarda un renglón en registro_ingresos una vez por día calendario
    por sesión (no una vez por cada página que visite, pero tampoco solo
    una vez por sesión): las sesiones no expiran solas, así que alguien
    que no cierra el navegador puede seguir usando la app días después
    sin volver a loguearse — si solo registráramos una vez por sesión,
    esa actividad real nunca aparecería en Actividad de Usuarios. Se
    engancha en los decoradores en vez de en /login para que funcione
    sin importar qué mecanismo de autenticación esté activo. Nunca debe
    tumbar la vista por un problema de logging."""
    hoy = datetime.now(TZ_LOCAL).date().isoformat()
    if session.get("ingreso_registrado") == hoy:
        return
    session["ingreso_registrado"] = hoy
    try:
        db = get_db()
        db.execute(
            "INSERT INTO registro_ingresos (usuario_id, usuario) VALUES (%s, %s)",
            (session.get("usuario_id"), session.get("usuario") or "?"),
        )
        db.commit()
        db.close()
    except Exception as e:
        print(f"Aviso: no se pudo registrar el ingreso ({e}).")


def sesion_activa():
    """True si hay una sesión logueada y completa (incluye usuario_id).
    Antes solo se checaba "logged_in": como las sesiones no expiran solas,
    una sesión vieja de antes de que existiera usuario_id podía seguir
    "logueada" indefinidamente pero sin usuario_id — eso hacía que, por
    ejemplo, las cotizaciones nuevas que creara esa persona se guardaran
    con creado_por_user_id en NULL (nadie identificable como su autor).
    Si falta, se limpia la sesión para forzar un re-login que la complete."""
    if session.get("logged_in") and session.get("usuario_id"):
        return True
    session.clear()
    return False


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not sesion_activa():
            return redirect(url_for("login"))
        registrar_ingreso()
        return view(*args, **kwargs)

    return wrapped


def admin_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not sesion_activa():
            return redirect(url_for("login"))
        registrar_ingreso()
        if not permisos_frescos_usuario().get("es_admin"):
            flash("Esa sección es solo para administradores.")
            return redirect(url_for("dashboard_plazas_vendedores"))
        return view(*args, **kwargs)

    return wrapped


def administracion_o_admin_required(view):
    """Como admin_required, pero también deja pasar a quien tenga el
    permiso individual de Administración (Catálogos → Permisos de
    Usuario) — para el catálogo de Clientes por Pagar, que es donde se
    captura el correo que usa el envío de cobranza de Administración."""
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not sesion_activa():
            return redirect(url_for("login"))
        registrar_ingreso()
        if not usuario_puede_ver_administracion():
            flash("Esa sección es solo para administradores.")
            return redirect(url_for("dashboard_plazas_vendedores"))
        return view(*args, **kwargs)

    return wrapped


def reportes_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not sesion_activa():
            return redirect(url_for("login"))
        registrar_ingreso()
        if not usuario_puede_ver_reportes():
            flash("No tienes permiso para ver Reportes.")
            return redirect(url_for(primera_pagina_permitida()))
        return view(*args, **kwargs)

    return wrapped


def catalogos_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not sesion_activa():
            return redirect(url_for("login"))
        registrar_ingreso()
        if not usuario_puede_ver_catalogos():
            flash("No tienes permiso para ver Catálogos.")
            return redirect(url_for(primera_pagina_permitida()))
        return view(*args, **kwargs)

    return wrapped


def crm_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not sesion_activa():
            return redirect(url_for("login"))
        registrar_ingreso()
        if not usuario_puede_ver_crm():
            flash("No tienes permiso para ver CRM.")
            return redirect(url_for(primera_pagina_permitida()))
        return view(*args, **kwargs)

    return wrapped


def pricing_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not sesion_activa():
            return redirect(url_for("login"))
        registrar_ingreso()
        if not usuario_puede_pricing():
            flash("No tienes permiso para ver Pricing.")
            return redirect(url_for(primera_pagina_permitida()))
        return view(*args, **kwargs)

    return wrapped


def transporte_terrestre_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not sesion_activa():
            return redirect(url_for("login"))
        registrar_ingreso()
        if not usuario_puede_transporte_terrestre():
            flash("No tienes permiso para ver Transporte Terrestre Internacional.")
            return redirect(url_for(primera_pagina_permitida()))
        return view(*args, **kwargs)

    return wrapped


def transporte_nacional_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not sesion_activa():
            return redirect(url_for("login"))
        registrar_ingreso()
        if not usuario_puede_transporte_nacional():
            flash("No tienes permiso para ver Transporte Nacional.")
            return redirect(url_for(primera_pagina_permitida()))
        return view(*args, **kwargs)

    return wrapped


def permisos_frescos_usuario():
    """app_user_permissions del usuario en sesión, leído en vivo de la base
    en cada request (cacheado con flask.g para no repetir la consulta
    dentro de la misma request) — no lo que se copió a la sesión al hacer
    login/SSO. Antes, si un admin cambiaba el permiso de alguien (quitarle
    "solo ver su información", darle de baja como admin, etc.), quien ya
    tenía la sesión abierta seguía operando con los permisos viejos hasta
    volver a loguearse — pasó de verdad con una cuenta restringida a
    "solo ver sus cuentas" (desarrollador) que, tras quitarle esa
    restricción, seguía viendo 0 cotizaciones porque su sesión no se había
    enterado del cambio. Regresa {} si no hay sesión o no hay fila de
    permisos (equivalente a "todo en False/None", igual que antes)."""
    if hasattr(g, "_permisos_frescos"):
        return g._permisos_frescos
    usuario_id = session.get("usuario_id")
    if not usuario_id:
        g._permisos_frescos = {}
        return g._permisos_frescos
    db = get_db()
    fila = db.execute("""
        SELECT
            coalesce(es_admin, false) AS es_admin,
            coalesce(es_master, false) AS es_master,
            coalesce(puede_exportar, false) AS puede_exportar,
            coalesce(puede_actualizar, false) AS puede_actualizar,
            coalesce(puede_borrar, false) AS puede_borrar,
            coalesce(puede_comisiones, false) AS puede_comisiones,
            coalesce(puede_ver_ventas, true) AS puede_ver_ventas,
            coalesce(puede_ver_reportes, true) AS puede_ver_reportes,
            coalesce(puede_ver_catalogos, false) AS puede_ver_catalogos,
            coalesce(puede_ver_crm, false) AS puede_ver_crm,
            coalesce(puede_pricing, false) AS puede_pricing,
            coalesce(puede_operativos, false) AS puede_operativos,
            coalesce(puede_transporte_terrestre, false) AS puede_transporte_terrestre,
            coalesce(puede_transporte_nacional, false) AS puede_transporte_nacional,
            coalesce(todas_las_plazas, false) AS todas_las_plazas,
            coalesce(puede_autorizar_minutas, false) AS puede_autorizar_minutas,
            coalesce(puede_ver_administracion, false) AS puede_ver_administracion,
            coalesce(puede_ver_antiguedad_saldos, false) AS puede_ver_antiguedad_saldos,
            vendedor_asociado, coalesce(solo_su_informacion, false) AS solo_su_informacion,
            cotizaciones_creador_extra,
            desarrollador_asociado, coalesce(solo_su_informacion_desarrollador, false) AS solo_su_informacion_desarrollador,
            coalesce(cotizaciones_solo_propias, false) AS cotizaciones_solo_propias
        FROM app_user_permissions WHERE user_id = %s
    """, (usuario_id,)).fetchone()
    db.close()
    g._permisos_frescos = dict(fila) if fila else {}
    return g._permisos_frescos


def plazas_permitidas_usuario():
    """None = el usuario en sesión ve todas las plazas (sin restricción).
    Si no es None, es el set de plazas que puede ver. Los administradores
    siempre ven todo, igual que quien tenga marcado "Todas las plazas" en
    Catálogos → Visibilidad de Plazas. El resto ve solo las plazas que se le
    hayan asignado ahí (ninguna hasta que un admin le asigne alguna)."""
    p = permisos_frescos_usuario()
    if p.get("es_admin") or p.get("todas_las_plazas"):
        return None
    usuario_id = session.get("usuario_id")
    if not usuario_id:
        return set()
    db = get_db()
    filas = db.execute("SELECT plaza FROM app_user_plazas WHERE user_id = %s", (usuario_id,)).fetchall()
    db.close()
    return {f["plaza"] for f in filas}


def vendedor_forzado_usuario():
    """None = el usuario en sesión ve la información de todos los
    vendedores de sus plazas permitidas (comportamiento normal). Si no es
    None, es el ÚNICO vendedor (tal cual está en catalogo_vendedores) cuya
    información puede ver — se le une, no la reemplaza, al filtro de plaza.
    Se activa desde Catálogos → Visualización de Plazas marcando "Solo ver
    su información" y asociando un vendedor del catálogo; los
    administradores nunca quedan restringidos así."""
    p = permisos_frescos_usuario()
    if p.get("es_admin"):
        return None
    if not p.get("solo_su_informacion"):
        return None
    return p.get("vendedor_asociado") or None


def desarrollador_forzado_usuario():
    """None = el usuario en sesión ve las cuentas de todos los
    desarrolladores (comportamiento normal). Si no es None, es el ÚNICO
    desarrollador (tal cual está en catalogo_desarrolladores) cuyas cuentas
    (asignacion_de_clientes.desarrollador) puede ver — análogo a
    vendedor_forzado_usuario() pero para el rol de Desarrollador/Customer,
    en vez del de Vendedor. Se activa desde Catálogos → Visualización de
    Plazas marcando "Solo ver sus cuentas" y asociando un desarrollador del
    catálogo; los administradores nunca quedan restringidos así. Aplica
    solo a CRM → Clientes/Contactos/Grupos/Cotizaciones — no a Dashboard,
    Venta diaria, Reportes ni Booking, que son vistas de desempeño de
    vendedor, no de cuentas."""
    p = permisos_frescos_usuario()
    if p.get("es_admin"):
        return None
    if not p.get("solo_su_informacion_desarrollador"):
        return None
    return p.get("desarrollador_asociado") or None


def vendedores_permitidos_usuario():
    """None = sin restricción por este mecanismo (comportamiento normal).
    Si no es None, es el CONJUNTO de vendedores (tal cual están en
    catalogo_vendedores) cuya información puede ver — a diferencia de
    vendedor_forzado_usuario() (uno solo), esto es una lista, para roles
    como "Sales Support" que dan seguimiento a varios vendedores puntuales
    sin ser dueños de ninguno y sin necesitar toda una plaza. Se configura
    en Catálogos → Visualización de Plazas. A propósito NO usa
    "cero filas = restringido a nada": como es opt-in y nuevo, cero filas
    significa que este mecanismo no aplica para ese usuario (se sigue
    rigiendo por plaza/vendedor_asociado como antes), no que no vea nada.
    Los administradores nunca quedan restringidos así."""
    if permisos_frescos_usuario().get("es_admin"):
        return None
    usuario_id = session.get("usuario_id")
    if not usuario_id:
        return None
    db = get_db()
    filas = db.execute(
        "SELECT vendedor FROM app_user_vendedores_permitidos WHERE user_id = %s", (usuario_id,)
    ).fetchall()
    db.close()
    if not filas:
        return None
    return {f["vendedor"] for f in filas}


def desarrolladores_permitidos_usuario():
    """Análogo a vendedores_permitidos_usuario() pero para un conjunto de
    desarrolladores — para roles como "Team Leader de Desarrolladores"
    (ve sus propias cuentas más las de un grupo puntual de otros
    desarrolladores, sin importar su plaza). Aplica solo a CRM →
    Clientes/Contactos/Grupos/Cotizaciones, igual que
    desarrollador_forzado_usuario(). Cero filas = este mecanismo no
    aplica (no "ve nada")."""
    if permisos_frescos_usuario().get("es_admin"):
        return None
    usuario_id = session.get("usuario_id")
    if not usuario_id:
        return None
    db = get_db()
    filas = db.execute(
        "SELECT desarrollador FROM app_user_desarrolladores_permitidos WHERE user_id = %s", (usuario_id,)
    ).fetchall()
    db.close()
    if not filas:
        return None
    return {f["desarrollador"] for f in filas}


def cotizaciones_solo_propias_usuario():
    """True si el usuario en sesión está restringido, en CRM →
    Cotizaciones, a ver únicamente las que él mismo creó
    (crm_cotizaciones.creado_por_user_id) — sin importar su plaza, vendedor
    o desarrollador asociado (esas restricciones son independientes de
    esta). No requiere elegir nada de un catálogo: compara directamente
    contra el user_id de la sesión. Se activa desde Catálogos →
    Visualización de Plazas marcando "Solo ver las que crea"; los
    administradores nunca quedan restringidos así."""
    p = permisos_frescos_usuario()
    if p.get("es_admin"):
        return False
    return bool(p.get("cotizaciones_solo_propias"))


def creador_extra_cotizaciones_usuario():
    """Excepción puntual sobre vendedor_forzado_usuario(): el correo de
    una persona más cuyas cotizaciones CREADAS POR ELLA (crm_cotizaciones.
    creado_por_user_id) también se reflejan a este usuario, pero SOLO en
    CRM → Cotizaciones — no en Booking, Clientes, Dashboard ni Reportes.
    No tiene que ser un vendedor del catálogo. Se configura junto con
    "Solo ver su información" en Catálogos → Visualización de Plazas.
    None si no aplica (incluye el caso de administradores, que ya ven
    todo). Aplica también a usuarios restringidos solo por plaza (p.ej. un
    Team Leader de Guadalajara que debe ver todo lo que cotiza su Sales
    Support, aunque sea para clientes de otras plazas) — no solo a quien
    tiene "Solo ver su información". En Inicio/Resultados no cambia nada:
    ahí se usa creador_extra_para_vendedor(), que sigue exigiendo ese
    candado, así que no se le suman cotizaciones ajenas a sus números."""
    p = permisos_frescos_usuario()
    if p.get("es_admin"):
        return None
    return p.get("cotizaciones_creador_extra") or None


def creador_extra_para_vendedor(vendedor):
    """Igual que creador_extra_cotizaciones_usuario(), pero resuelto a
    partir del VENDEDOR QUE SE ESTÁ VIENDO (típicamente el filtro
    Vendedor de CRM → Inicio/Resultados) en vez de la sesión de quien
    mira — para que un administrador (o cualquiera con más jerarquía) que
    filtra por ese vendedor también vea reflejadas esas cotizaciones,
    igual que las ve el propio vendedor restringido al entrar con su
    usuario. None si ese vendedor no tiene la excepción configurada en
    Catálogos → Visualización de Plazas (o no se pasó ningún vendedor)."""
    if not vendedor:
        return None
    db = get_db()
    fila = db.execute("""
        SELECT cotizaciones_creador_extra FROM app_user_permissions
        WHERE solo_su_informacion = true
          AND cotizaciones_creador_extra IS NOT NULL
          AND upper(trim(vendedor_asociado)) = upper(trim(%s))
        LIMIT 1
    """, (vendedor,)).fetchone()
    db.close()
    return fila["cotizaciones_creador_extra"] if fila else None


def usuario_puede_operar_tarea(vendedor_tarea):
    """True si el usuario en sesión puede ver/editar/borrar/autorizar una
    tarea de CRM → Tareas de este vendedor: respeta tanto su plaza
    permitida como (si está activo) el candado de "solo su información"."""
    vendedor_forzado = vendedor_forzado_usuario()
    if vendedor_forzado and normalizar(vendedor_tarea) != normalizar(vendedor_forzado):
        return False
    plazas_permitidas = plazas_permitidas_usuario()
    if plazas_permitidas is None:
        return True
    db = get_db()
    plaza = db.execute(
        "SELECT plaza FROM catalogo_vendedores WHERE upper(trim(vendedor)) = upper(trim(%s))", (vendedor_tarea,)
    ).fetchone()
    db.close()
    return (plaza["plaza"] if plaza else None) in plazas_permitidas


def usuario_puede_ver_cotizacion(db, cliente_folio, cotizacion_id=None):
    """True si el usuario en sesión puede ver/editar/borrar/clonar una
    cotización, según sus plazas permitidas y (si aplica) su candado de
    "solo su información" — mismo criterio que el listado de Cotizaciones
    (construir_cotizaciones_crm): las de prospecto (cliente_folio None)
    son visibles para cualquiera con acceso al CRM; las de cliente real
    heredan la plaza y el vendedor asignado a ese cliente. Si el usuario
    tiene configurada la excepción de "también ver las cotizaciones que
    cree [correo]" (Catálogos → Visualización de Plazas), esa excepción
    aplica sin importar el cliente — por eso hace falta `cotizacion_id`
    para poder resolver quién la creó. "Solo ver las que crea" es otra
    restricción aparte, independiente de plaza/vendedor/desarrollador."""
    creador_extra = creador_extra_cotizaciones_usuario()
    if creador_extra and cotizacion_id is not None:
        fila_creador = db.execute(
            "SELECT cu.email AS correo FROM crm_cotizaciones co "
            "LEFT JOIN auth.users cu ON cu.id = co.creado_por_user_id WHERE co.id = %s",
            (cotizacion_id,),
        ).fetchone()
        if fila_creador and fila_creador["correo"] and fila_creador["correo"].lower() == creador_extra.lower():
            return True
    fila_dueno = None
    if cotizacion_id is not None:
        fila_dueno = db.execute(
            "SELECT creado_por_user_id FROM crm_cotizaciones WHERE id = %s", (cotizacion_id,)
        ).fetchone()
    if cotizaciones_solo_propias_usuario():
        if not fila_dueno or str(fila_dueno["creado_por_user_id"] or "") != str(session.get("usuario_id") or ""):
            return False
    # Lo que YO mismo creé siempre se ve, sin importar plaza/vendedor/
    # desarrollador — mismo criterio que ya aplica construir_cotizaciones_crm
    # en el listado (es_creacion_propia): de otro modo alguien con "solo ver
    # su información"/"solo ver sus cuentas" veía la cotización en su lista
    # pero le salía en blanco al abrir el detalle, porque este chequeo no
    # tenía la misma excepción.
    es_creacion_propia = bool(
        fila_dueno and session.get("usuario_id")
        and str(fila_dueno["creado_por_user_id"] or "") == str(session.get("usuario_id"))
    )
    if es_creacion_propia:
        return True
    vendedor_forzado = vendedor_forzado_usuario()
    plazas_permitidas = plazas_permitidas_usuario()
    desarrollador_forzado = desarrollador_forzado_usuario()
    vendedores_permitidos = vendedores_permitidos_usuario()
    desarrolladores_permitidos = desarrolladores_permitidos_usuario()
    if cliente_folio is None:
        # Un prospecto no tiene plaza/vendedor que restringir vía cliente,
        # pero si el usuario está limitado a "solo ver su información"
        # (vendedor) o "solo ver sus cuentas" (desarrollador), solo debe
        # poder ver los prospectos que él mismo creó — igual que ya filtra
        # construir_cotizaciones_crm en el listado (antes solo se
        # comprobaba desarrollador_forzado, así que el prospecto de un
        # vendedor restringido se le seguía viendo a otro vendedor
        # restringido).
        if (
            vendedor_forzado is None and desarrollador_forzado is None
            and vendedores_permitidos is None and desarrolladores_permitidos is None
            and plazas_permitidas is None
        ) or cotizacion_id is None:
            return True
        fila_creador = db.execute("""
            SELECT f.nombre_firma, cu.email AS creador_correo, crp.vendedor_asociado AS creador_vendedor_asociado, crp.desarrollador_asociado AS creador_desarrollador_asociado
            FROM crm_cotizaciones co
            LEFT JOIN crm_firmas f ON f.user_id = co.creado_por_user_id
            LEFT JOIN auth.users cu ON cu.id = co.creado_por_user_id
            LEFT JOIN app_user_permissions crp ON crp.user_id = co.creado_por_user_id
            WHERE co.id = %s
        """, (cotizacion_id,)).fetchone()
        identidad_creador = normalizar(
            (fila_creador["creador_vendedor_asociado"] if fila_creador else None)
            or (fila_creador["creador_desarrollador_asociado"] if fila_creador else None)
            or quitar_titulo(fila_creador["nombre_firma"] if fila_creador else None)
            or nombre_desde_correo(fila_creador["creador_correo"] if fila_creador else None)
        )
        if vendedor_forzado is not None and identidad_creador != normalizar(vendedor_forzado):
            return False
        if vendedores_permitidos is not None and identidad_creador not in {normalizar(v) for v in vendedores_permitidos}:
            return False
        if desarrollador_forzado is not None and identidad_creador != normalizar(desarrollador_forzado):
            return False
        if desarrolladores_permitidos is not None and identidad_creador not in {normalizar(d) for d in desarrolladores_permitidos}:
            return False
        if plazas_permitidas is not None:
            # Mismo criterio que el listado: la plaza del prospecto es la de
            # quien lo creó (vendedor o desarrollador del catálogo).
            fila_plaza = db.execute("""
                SELECT coalesce(
                    (SELECT plaza FROM catalogo_vendedores WHERE upper(trim(vendedor)) = %s LIMIT 1),
                    (SELECT plaza FROM catalogo_desarrolladores WHERE upper(trim(desarrollador)) = %s LIMIT 1)
                ) AS plaza
            """, (identidad_creador, identidad_creador)).fetchone()
            if not fila_plaza or fila_plaza["plaza"] not in plazas_permitidas:
                return False
        return True
    if (
        plazas_permitidas is None and not vendedor_forzado and not desarrollador_forzado
        and vendedores_permitidos is None and desarrolladores_permitidos is None
    ):
        return True
    fila = db.execute("""
        SELECT ac.vendedor, ac.desarrollador, cv.plaza
        FROM asignacion_de_clientes ac
        LEFT JOIN catalogo_vendedores cv ON upper(trim(cv.vendedor)) = upper(trim(ac.vendedor))
        WHERE ac.folio = %s
    """, (cliente_folio,)).fetchone()
    if vendedor_forzado and normalizar(fila["vendedor"] if fila else None) != normalizar(vendedor_forzado):
        return False
    if vendedores_permitidos is not None and normalizar(fila["vendedor"] if fila else None) not in {
        normalizar(v) for v in vendedores_permitidos
    }:
        return False
    if desarrollador_forzado and not coincide_desarrollador(desarrollador_forzado, fila["desarrollador"] if fila else None):
        return False
    if desarrolladores_permitidos is not None and not any(
        coincide_desarrollador(d, fila["desarrollador"] if fila else None) for d in desarrolladores_permitidos
    ):
        return False
    if plazas_permitidas is None:
        return True
    plaza = (fila["plaza"] if fila else None) or "#N/D"
    return plaza in plazas_permitidas


def cotizacion_visible_para_usuario(db, cotizacion_id):
    """True si la cotización existe y el usuario en sesión tiene permiso de
    plaza para operar sobre ella. Úsala al inicio de cualquier ruta que
    reciba un cotizacion_id, antes de mostrar/editar/borrar nada."""
    fila = db.execute("SELECT cliente_folio FROM crm_cotizaciones WHERE id = %s", (cotizacion_id,)).fetchone()
    if fila is None:
        return False
    return usuario_puede_ver_cotizacion(db, fila["cliente_folio"], cotizacion_id)


def usuario_puede_ver_contacto(db, contacto_id):
    """True si el usuario en sesión puede ver/editar/borrar este contacto,
    según sus plazas permitidas y (si aplica) su candado de "solo su
    información" — mismo criterio que el listado de Contactos
    (construir_contactos_crm): un contacto solo es visible si tiene AL MENOS
    un cliente asociado que caiga en una plaza/vendedor permitido para el
    usuario. Uno sin ningún cliente asociado no es visible para nadie con
    restricción de plaza/vendedor (solo para quien ve todas las plazas)."""
    plazas_permitidas = plazas_permitidas_usuario()
    vendedor_forzado = vendedor_forzado_usuario()
    desarrollador_forzado = desarrollador_forzado_usuario()
    vendedores_permitidos = vendedores_permitidos_usuario()
    desarrolladores_permitidos = desarrolladores_permitidos_usuario()
    if (
        plazas_permitidas is None and not vendedor_forzado and not desarrollador_forzado
        and vendedores_permitidos is None and desarrolladores_permitidos is None
    ):
        return True
    filas = db.execute("""
        SELECT DISTINCT ac.vendedor, ac.desarrollador, cv.plaza
        FROM crm_contacto_clientes cc
        JOIN asignacion_de_clientes ac ON ac.folio = cc.cliente_folio
        LEFT JOIN catalogo_vendedores cv ON upper(trim(cv.vendedor)) = upper(trim(ac.vendedor))
        WHERE cc.contacto_id = %s
    """, (contacto_id,)).fetchall()
    if not filas:
        return False
    if vendedor_forzado:
        vendedores_contacto = {normalizar(f["vendedor"]) for f in filas}
        if normalizar(vendedor_forzado) not in vendedores_contacto:
            return False
    if vendedores_permitidos is not None:
        vendedores_contacto = {normalizar(f["vendedor"]) for f in filas}
        if not (vendedores_contacto & {normalizar(v) for v in vendedores_permitidos}):
            return False
    if desarrollador_forzado:
        desarrolladores_contacto = [f["desarrollador"] for f in filas if f["desarrollador"]]
        if not any(coincide_desarrollador(desarrollador_forzado, d) for d in desarrolladores_contacto):
            return False
    if desarrolladores_permitidos is not None:
        desarrolladores_contacto = [f["desarrollador"] for f in filas if f["desarrollador"]]
        if not any(
            coincide_desarrollador(d, dc) for d in desarrolladores_permitidos for dc in desarrolladores_contacto
        ):
            return False
    if plazas_permitidas is None:
        return True
    plazas_contacto = {(f["plaza"] or "#N/D") for f in filas}
    return bool(plazas_contacto & plazas_permitidas)


def usuario_puede_exportar():
    """True = el usuario en sesión puede usar los botones "Exportar". Los
    administradores siempre pueden; para el resto se usa el permiso
    guardado en sesión al hacer login (app_user_permissions.puede_exportar)."""
    p = permisos_frescos_usuario()
    if p.get("es_admin"):
        return True
    return bool(p.get("puede_exportar"))


def usuario_puede_actualizar():
    """True = el usuario en sesión puede usar el botón "Actualizar" para
    regenerar el reporte desde CargoLink (acción sensible: reemplaza todos
    los bookings). Los administradores siempre pueden; para el resto se usa
    el permiso guardado en sesión al hacer login
    (app_user_permissions.puede_actualizar), otorgado desde Catálogos →
    Permiso de Actualizar."""
    p = permisos_frescos_usuario()
    if p.get("es_admin"):
        return True
    return bool(p.get("puede_actualizar"))


def usuario_puede_comisiones():
    """True = el usuario en sesión puede ver la pestaña y la pantalla de
    Comisiones. Los administradores siempre pueden; para el resto se usa
    el permiso guardado en sesión al hacer login
    (app_user_permissions.puede_comisiones), otorgado desde Catálogos →
    Permiso de Comisiones."""
    p = permisos_frescos_usuario()
    if p.get("es_admin"):
        return True
    return bool(p.get("puede_comisiones"))


def usuario_puede_pricing():
    """True = el usuario en sesión puede ver la pestaña Pricing (bandeja de
    solicitudes Marítimo/Aéreo de todas las cotizaciones, para contestarlas).
    Los administradores siempre pueden; para el resto se usa el permiso
    guardado en sesión al hacer login (app_user_permissions.puede_pricing),
    otorgado desde Catálogos → Permisos de Usuario."""
    p = permisos_frescos_usuario()
    if p.get("es_admin"):
        return True
    return bool(p.get("puede_pricing"))


def usuario_puede_transporte_terrestre():
    """Igual que usuario_puede_pricing(), pero para la bandeja de solicitudes
    de Transporte Terrestre Internacional (otro departamento, mismo patrón:
    app_user_permissions.puede_transporte_terrestre)."""
    p = permisos_frescos_usuario()
    if p.get("es_admin"):
        return True
    return bool(p.get("puede_transporte_terrestre"))


def usuario_puede_transporte_nacional():
    """Igual que usuario_puede_transporte_terrestre(), pero para la bandeja
    de solicitudes de Transporte Nacional (app_user_permissions.
    puede_transporte_nacional)."""
    p = permisos_frescos_usuario()
    if p.get("es_admin"):
        return True
    return bool(p.get("puede_transporte_nacional"))


def usuario_puede_ver_ventas():
    """True = el usuario en sesión puede ver la pestaña Información de
    Ventas. Los administradores siempre pueden; para el resto se usa el
    permiso guardado en sesión al hacer login
    (app_user_permissions.puede_ver_ventas), otorgado desde Catálogos →
    Permisos de Usuario."""
    p = permisos_frescos_usuario()
    if p.get("es_admin"):
        return True
    return bool(p.get("puede_ver_ventas"))


def usuario_puede_ver_reportes():
    """True = el usuario en sesión puede ver la pestaña Reportes (y sus
    subpáginas: por vendedor, clientes asignados, clientes mensual). Los
    administradores siempre pueden; para el resto se usa el permiso
    guardado en sesión al hacer login (app_user_permissions.puede_ver_reportes),
    otorgado desde Catálogos → Permisos de Usuario."""
    p = permisos_frescos_usuario()
    if p.get("es_admin"):
        return True
    return bool(p.get("puede_ver_reportes"))


def usuario_puede_ver_catalogos():
    """True = el usuario en sesión puede ver la pantalla principal de
    Catálogos. Los administradores siempre pueden; para el resto se usa el
    permiso guardado en sesión al hacer login
    (app_user_permissions.puede_ver_catalogos), otorgado desde Catálogos →
    Permisos de Usuario. Las herramientas individuales dentro de Catálogos
    (vendedores, presupuesto, permisos de usuario, etc.) siguen siendo
    exclusivas de administradores."""
    p = permisos_frescos_usuario()
    if p.get("es_admin"):
        return True
    return bool(p.get("puede_ver_catalogos"))


def usuario_puede_autorizar_minutas():
    """True = puede leer y autorizar una minuta de Tareas (CRM → Tareas)
    para que cuente en el Scorecard de Resultados. Permiso individual
    (app_user_permissions.puede_autorizar_minutas, otorgado desde
    Catálogos → Permisos de Usuario); los administradores siempre pueden."""
    p = permisos_frescos_usuario()
    if p.get("es_admin"):
        return True
    return bool(p.get("puede_autorizar_minutas"))


def usuario_puede_ver_administracion():
    """True = puede ver la pestaña Administración (antigüedad de saldos y
    envío de correos de cobranza). Permiso individual
    (app_user_permissions.puede_ver_administracion, otorgado desde
    Catálogos → Permisos de Usuario); los administradores siempre pueden."""
    p = permisos_frescos_usuario()
    if p.get("es_admin"):
        return True
    return bool(p.get("puede_ver_administracion"))


def usuario_puede_ver_antiguedad_saldos():
    """True = puede ver la pestaña Antigüedad de Saldos (Egresos/
    proveedores). Permiso individual (app_user_permissions.
    puede_ver_antiguedad_saldos, otorgado desde Catálogos → Permisos de
    Usuario); quien ya tiene Administración también puede, igual que los
    administradores."""
    p = permisos_frescos_usuario()
    if p.get("es_admin"):
        return True
    return bool(p.get("puede_ver_administracion")) or bool(p.get("puede_ver_antiguedad_saldos"))


def plazas_con_crm_habilitado():
    """Plazas a las que Catálogos → CRM por Plaza les dio acceso a CRM
    completo (todo usuario asignado a esa plaza en Visibilidad de Plazas
    puede entrar, sin necesidad de un permiso individual)."""
    db = get_db()
    filas = db.execute("SELECT plaza FROM crm_plazas_habilitadas").fetchall()
    db.close()
    return {f["plaza"] for f in filas}


def plazas_asignadas_usuario_sesion():
    """Las plazas que Visibilidad de Plazas le asignó directamente al
    usuario en sesión (sin importar la bandera 'todas_las_plazas'), para
    decidir accesos que se otorgan por plaza, como CRM."""
    usuario_id = session.get("usuario_id")
    if not usuario_id:
        return set()
    db = get_db()
    filas = db.execute("SELECT plaza FROM app_user_plazas WHERE user_id = %s", (usuario_id,)).fetchall()
    db.close()
    return {f["plaza"] for f in filas}


def usuario_puede_ver_crm():
    """True = el usuario en sesión puede ver la pestaña CRM. Los
    administradores siempre pueden. Para el resto, hay dos caminos que se
    combinan (basta con uno): el permiso individual guardado en sesión al
    hacer login (app_user_permissions.puede_ver_crm, otorgado desde
    Catálogos → Permisos de Usuario), o que alguna de sus plazas asignadas
    (Catálogos → Visibilidad de Plazas) tenga CRM habilitado por plaza
    (Catálogos → CRM por Plaza)."""
    p = permisos_frescos_usuario()
    if p.get("es_admin"):
        return True
    if p.get("puede_ver_crm"):
        return True
    plazas_habilitadas = plazas_con_crm_habilitado()
    if not plazas_habilitadas:
        return False
    return bool(plazas_asignadas_usuario_sesion() & plazas_habilitadas)


def primera_pagina_permitida():
    """Nombre de la ruta a la que mandar al usuario en sesión: la primera
    sección para la que sí tiene permiso de ver, en el mismo orden del menú."""
    if permisos_frescos_usuario().get("es_admin"):
        return "dashboard"
    if usuario_puede_ver_ventas():
        return "dashboard_plazas_vendedores"
    if usuario_puede_ver_reportes():
        return "reportes_graficas"
    if usuario_puede_comisiones():
        return "comisiones"
    if usuario_puede_ver_administracion():
        return "administracion_antiguedad_saldos"
    if usuario_puede_ver_crm():
        return "crm"
    if usuario_puede_pricing():
        return "pricing"
    if usuario_puede_transporte_terrestre():
        return "transporte_terrestre"
    if usuario_puede_transporte_nacional():
        return "transporte_nacional"
    if usuario_puede_ver_catalogos():
        return "catalogos"
    return "login"


@app.context_processor
def inject_permisos():
    return {
        "puede_exportar": usuario_puede_exportar(),
        "puede_actualizar": usuario_puede_actualizar(),
        "puede_comisiones": usuario_puede_comisiones(),
        "puede_ver_ventas": usuario_puede_ver_ventas(),
        "puede_ver_reportes": usuario_puede_ver_reportes(),
        "puede_ver_catalogos": usuario_puede_ver_catalogos(),
        "puede_ver_crm": usuario_puede_ver_crm(),
        "puede_pricing": usuario_puede_pricing(),
        "puede_transporte_terrestre": usuario_puede_transporte_terrestre(),
        "puede_transporte_nacional": usuario_puede_transporte_nacional(),
        "puede_autorizar_minutas": usuario_puede_autorizar_minutas(),
        "puede_ver_administracion": usuario_puede_ver_administracion(),
        "puede_ver_antiguedad_saldos": usuario_puede_ver_antiguedad_saldos(),
        "reporte_ventas_url": url_for(primera_pagina_permitida()) if session.get("logged_in") else None,
    }


@app.context_processor
def inject_notificaciones_pricing():
    """Campana de notificaciones (arriba a la derecha) para quien atiende
    Transporte Nacional y/o Transporte Terrestre Internacional: solicitudes
    nuevas (o regresadas con comentarios, en Nacional) que el operativo
    todavía no ha abierto. Cada aviso trae su sección y liga."""
    if not session.get("logged_in"):
        return {"notificaciones_pricing": None}
    ve_nacional = usuario_puede_transporte_nacional()
    ve_terrestre = usuario_puede_transporte_terrestre()
    if not (ve_nacional or ve_terrestre):
        return {"notificaciones_pricing": None}
    avisos = []
    try:
        db = get_db()
        if ve_nacional:
            for n in db.execute("""
                SELECT s.id, s.referencia, s.creado_por, s.reenviado_en, s.creado_en,
                       ac.razon_social AS cliente_nombre
                FROM crm_solicitudes_transporte_nacional s
                LEFT JOIN crm_cotizaciones co ON co.id = s.cotizacion_id
                LEFT JOIN asignacion_de_clientes ac ON ac.folio = co.cliente_folio
                WHERE """ + SQL_TN_NUEVA_PARA_PRICING + """
                ORDER BY coalesce(s.reenviado_en, s.creado_en) DESC
                LIMIT 30
            """).fetchall():
                avisos.append({
                    "seccion": "Transporte Nacional", "referencia": n["referencia"],
                    "url": url_for("transporte_nacional_detalle", solicitud_id=n["id"]),
                    "editada": bool(n["reenviado_en"]), "cuando": n["reenviado_en"] or n["creado_en"],
                    "detalle": n["cliente_nombre"] or n["creado_por"] or "",
                })
        if ve_terrestre:
            for n in db.execute("""
                SELECT s.id, s.referencia, s.creado_por, s.creado_en,
                       ac.razon_social AS cliente_nombre
                FROM crm_solicitudes_transporte_terrestre s
                LEFT JOIN crm_cotizaciones co ON co.id = s.cotizacion_id
                LEFT JOIN asignacion_de_clientes ac ON ac.folio = co.cliente_folio
                WHERE """ + SQL_TTI_NUEVA_PARA_PRICING + """
                ORDER BY s.creado_en DESC
                LIMIT 30
            """).fetchall():
                avisos.append({
                    "seccion": "Terrestre Internacional", "referencia": n["referencia"],
                    "url": url_for("transporte_terrestre_detalle", solicitud_id=n["id"]),
                    "editada": False, "cuando": n["creado_en"],
                    "detalle": n["cliente_nombre"] or n["creado_por"] or "",
                })
        db.close()
    except Exception:
        return {"notificaciones_pricing": None}
    return {"notificaciones_pricing": avisos}


def autenticar_contra_catalogo_accesos(email, password):
    """Valida el correo/contraseña contra el catálogo de accesos de
    Seguimiento de Importaciones (auth.users + app_user_permissions, mismo
    proyecto Supabase). Regresa la fila del usuario si es válido y la cuenta
    no está deshabilitada, o None si no."""
    db = get_db()
    fila = db.execute(
        """
        SELECT
            u.id, u.email,
            (u.encrypted_password IS NOT NULL
                AND extensions.crypt(%(password)s, u.encrypted_password) = u.encrypted_password) AS password_ok,
            (u.banned_until IS NOT NULL AND u.banned_until > now()) AS baneado,
            coalesce(p.es_admin, false) AS es_admin,
            coalesce(p.puede_exportar, false) AS puede_exportar,
            coalesce(p.puede_actualizar, false) AS puede_actualizar,
            coalesce(p.puede_comisiones, false) AS puede_comisiones,
            coalesce(p.puede_ver_ventas, true) AS puede_ver_ventas,
            coalesce(p.puede_ver_reportes, true) AS puede_ver_reportes,
            coalesce(p.puede_ver_catalogos, false) AS puede_ver_catalogos,
            coalesce(p.puede_ver_crm, false) AS puede_ver_crm,
            coalesce(p.puede_pricing, false) AS puede_pricing,
            coalesce(p.puede_transporte_terrestre, false) AS puede_transporte_terrestre,
            coalesce(p.puede_transporte_nacional, false) AS puede_transporte_nacional,
            coalesce(p.todas_las_plazas, false) AS todas_las_plazas,
            coalesce(p.puede_borrar, false) AS puede_borrar,
            coalesce(p.puede_operativos, false) AS puede_operativos,
            coalesce(p.es_master, false) AS es_master,
            coalesce(p.puede_autorizar_minutas, false) AS puede_autorizar_minutas,
            coalesce(p.puede_ver_administracion, false) AS puede_ver_administracion,
            p.vendedor_asociado, coalesce(p.solo_su_informacion, false) AS solo_su_informacion,
            p.cotizaciones_creador_extra,
            p.desarrollador_asociado, coalesce(p.solo_su_informacion_desarrollador, false) AS solo_su_informacion_desarrollador,
            coalesce(p.cotizaciones_solo_propias, false) AS cotizaciones_solo_propias
        FROM auth.users u
        LEFT JOIN public.app_user_permissions p ON p.user_id = u.id
        WHERE lower(u.email) = lower(%(email)s)
        """,
        {"email": email, "password": password},
    ).fetchone()
    db.close()
    if not fila or not fila["password_ok"] or fila["baneado"]:
        return None
    return fila


INTENTOS_LOGIN_LIMITE = 5
INTENTOS_LOGIN_VENTANA_MIN = 15


def intentos_login_bloqueado(db, email):
    """True si este correo ya acumuló demasiados intentos fallidos en la
    ventana reciente. Se guarda en Postgres (no en memoria del proceso)
    porque en Vercel cada invocación puede caer en una instancia distinta —
    un contador en memoria no serviría para frenar fuerza bruta real."""
    fila = db.execute(
        "SELECT count(*) AS n FROM intentos_login "
        "WHERE lower(email) = lower(%s) AND exitoso = false "
        "AND creado_en > now() - make_interval(mins => %s)",
        (email, INTENTOS_LOGIN_VENTANA_MIN),
    ).fetchone()
    return fila["n"] >= INTENTOS_LOGIN_LIMITE


def registrar_intento_login(db, email, exitoso):
    db.execute("INSERT INTO intentos_login (email, exitoso) VALUES (%s, %s)", (email, exitoso))
    db.commit()


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        email = request.form.get("email", "").strip()
        clave = request.form.get("password", "")

        db = get_db()
        if email and intentos_login_bloqueado(db, email):
            db.close()
            flash(f"Demasiados intentos fallidos. Espera {INTENTOS_LOGIN_VENTANA_MIN} minutos e inténtalo de nuevo.")
            return render_template("login.html")

        fila = autenticar_contra_catalogo_accesos(email, clave)
        if email:
            registrar_intento_login(db, email, fila is not None)
        db.close()

        if fila:
            session.permanent = True
            session["logged_in"] = True
            session["usuario"] = fila["email"]
            session["usuario_id"] = str(fila["id"])
            session["es_admin"] = bool(fila["es_admin"])
            session["puede_exportar"] = bool(fila["puede_exportar"])
            session["puede_actualizar"] = bool(fila["puede_actualizar"])
            session["puede_comisiones"] = bool(fila["puede_comisiones"])
            session["puede_ver_ventas"] = bool(fila["puede_ver_ventas"])
            session["puede_ver_reportes"] = bool(fila["puede_ver_reportes"])
            session["puede_ver_catalogos"] = bool(fila["puede_ver_catalogos"])
            session["puede_ver_crm"] = bool(fila["puede_ver_crm"])
            session["puede_pricing"] = bool(fila["puede_pricing"])
            session["puede_transporte_terrestre"] = bool(fila["puede_transporte_terrestre"])
            session["puede_transporte_nacional"] = bool(fila["puede_transporte_nacional"])
            session["todas_las_plazas"] = bool(fila["todas_las_plazas"])
            session["puede_autorizar_minutas"] = bool(fila["puede_autorizar_minutas"])
            session["puede_ver_administracion"] = bool(fila["puede_ver_administracion"])
            session["vendedor_asociado"] = fila["vendedor_asociado"]
            session["solo_su_informacion"] = bool(fila["solo_su_informacion"])
            session["cotizaciones_creador_extra"] = fila["cotizaciones_creador_extra"]
            session["desarrollador_asociado"] = fila["desarrollador_asociado"]
            session["solo_su_informacion_desarrollador"] = bool(fila["solo_su_informacion_desarrollador"])
            session["cotizaciones_solo_propias"] = bool(fila["cotizaciones_solo_propias"])
            destino = primera_pagina_permitida()
            return redirect(url_for(destino))
        flash("Correo o contraseña incorrectos.")
    return render_template("login.html")


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


def verificar_token_sso(token):
    """Valida un token de acceso único emitido por Seguimiento de
    Importaciones para no pedir login de nuevo (mismo catálogo de accesos):
    HMAC-SHA256 sobre {email, iat} con un secreto compartido
    (SSO_SHARED_SECRET) y vigencia corta. Regresa el email si es válido."""
    if not SSO_SHARED_SECRET or not token or "." not in token:
        return None
    payload_b64, firma = token.rsplit(".", 1)
    esperada = hmac.new(
        SSO_SHARED_SECRET.encode(), payload_b64.encode(), hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(firma, esperada):
        return None
    try:
        relleno = "=" * (-len(payload_b64) % 4)
        payload = json.loads(base64.urlsafe_b64decode(payload_b64 + relleno))
        email = payload["email"]
        iat = float(payload["iat"])
    except (ValueError, KeyError, TypeError):
        return None
    if not (-5 <= time.time() - iat <= SSO_TOKEN_TTL_SEGUNDOS):
        return None
    return email


def _siguiente_sso_valido(next_path):
    """Solo permite redirigir dentro de esta misma app tras el SSO — una
    ruta relativa, nunca una URL completa (evita usar /sso como open-redirect)."""
    # "/\evil.com" lo interpretan algunos navegadores como "//evil.com".
    if not next_path or not next_path.startswith("/") or next_path.startswith("//") or "\\" in next_path:
        return None
    return next_path


@app.route("/sso")
def sso():
    email = verificar_token_sso(request.args.get("token", ""))
    if not email:
        flash("El enlace de acceso expiró o no es válido. Inicia sesión normalmente.")
        return redirect(url_for("login"))

    db = get_db()
    fila = db.execute(
        """
        SELECT
            u.id, u.email,
            (u.banned_until IS NOT NULL AND u.banned_until > now()) AS baneado,
            coalesce(p.es_admin, false) AS es_admin,
            coalesce(p.puede_exportar, false) AS puede_exportar,
            coalesce(p.puede_actualizar, false) AS puede_actualizar,
            coalesce(p.puede_comisiones, false) AS puede_comisiones,
            coalesce(p.puede_ver_ventas, true) AS puede_ver_ventas,
            coalesce(p.puede_ver_reportes, true) AS puede_ver_reportes,
            coalesce(p.puede_ver_catalogos, false) AS puede_ver_catalogos,
            coalesce(p.puede_ver_crm, false) AS puede_ver_crm,
            coalesce(p.puede_pricing, false) AS puede_pricing,
            coalesce(p.puede_transporte_terrestre, false) AS puede_transporte_terrestre,
            coalesce(p.puede_transporte_nacional, false) AS puede_transporte_nacional,
            coalesce(p.todas_las_plazas, false) AS todas_las_plazas,
            coalesce(p.puede_autorizar_minutas, false) AS puede_autorizar_minutas,
            coalesce(p.puede_ver_administracion, false) AS puede_ver_administracion,
            p.vendedor_asociado, coalesce(p.solo_su_informacion, false) AS solo_su_informacion,
            p.cotizaciones_creador_extra,
            p.desarrollador_asociado, coalesce(p.solo_su_informacion_desarrollador, false) AS solo_su_informacion_desarrollador,
            coalesce(p.cotizaciones_solo_propias, false) AS cotizaciones_solo_propias
        FROM auth.users u
        LEFT JOIN public.app_user_permissions p ON p.user_id = u.id
        WHERE lower(u.email) = lower(%(email)s)
        """,
        {"email": email},
    ).fetchone()
    db.close()

    if not fila or fila["baneado"]:
        flash("Tu cuenta no tiene acceso a esta app.")
        return redirect(url_for("login"))

    session.permanent = True
    session["logged_in"] = True
    session["usuario"] = fila["email"]
    session["usuario_id"] = str(fila["id"])
    session["es_admin"] = bool(fila["es_admin"])
    session["puede_exportar"] = bool(fila["puede_exportar"])
    session["puede_actualizar"] = bool(fila["puede_actualizar"])
    session["puede_comisiones"] = bool(fila["puede_comisiones"])
    session["puede_ver_ventas"] = bool(fila["puede_ver_ventas"])
    session["puede_ver_reportes"] = bool(fila["puede_ver_reportes"])
    session["puede_ver_catalogos"] = bool(fila["puede_ver_catalogos"])
    session["puede_ver_crm"] = bool(fila["puede_ver_crm"])
    session["puede_pricing"] = bool(fila["puede_pricing"])
    session["puede_transporte_terrestre"] = bool(fila["puede_transporte_terrestre"])
    session["puede_transporte_nacional"] = bool(fila["puede_transporte_nacional"])
    session["todas_las_plazas"] = bool(fila["todas_las_plazas"])
    session["puede_autorizar_minutas"] = bool(fila["puede_autorizar_minutas"])
    session["puede_ver_administracion"] = bool(fila["puede_ver_administracion"])
    session["vendedor_asociado"] = fila["vendedor_asociado"]
    session["solo_su_informacion"] = bool(fila["solo_su_informacion"])
    session["cotizaciones_creador_extra"] = fila["cotizaciones_creador_extra"]
    session["desarrollador_asociado"] = fila["desarrollador_asociado"]
    session["solo_su_informacion_desarrollador"] = bool(fila["solo_su_informacion_desarrollador"])
    session["cotizaciones_solo_propias"] = bool(fila["cotizaciones_solo_propias"])

    destino = _siguiente_sso_valido(request.args.get("next")) or url_for(primera_pagina_permitida())
    return redirect(destino)


@app.route("/", methods=["GET"])
@admin_required
def dashboard():
    return render_template("dashboard.html", resultado=session.pop("resultado", None))


def registrar_cambios_bookings(cur, fecha_inicio, fecha_fin, bookings_nuevos):
    """Compara reporte_bookings (rango actual) contra la descarga nueva y
    guarda las diferencias en reporte_bookings_cambios."""
    anteriores = {
        r["referencia"]: r for r in cur.execute(
            "SELECT referencia, vendedor, cliente_servicio, fecha, venta, profit FROM reporte_bookings "
            "WHERE fecha >= %s AND fecha < (%s::date + interval '1 day')", (fecha_inicio, fecha_fin),
        ).fetchall()
    }
    nuevos = {b["referencia"]: b for b in bookings_nuevos if b.get("referencia")}

    def num(v):
        try:
            return round(float(v or 0), 2)
        except (TypeError, ValueError):
            return 0.0

    cambios = []
    for ref, a in anteriores.items():
        n = nuevos.get(ref)
        if n is None:
            cambios.append((ref, "eliminado", a["vendedor"], None, num(a["profit"]), None, num(a["venta"]), None, a["cliente_servicio"], a["fecha"]))
            continue
        cambio_monto = abs(num(a["profit"]) - num(n["profit"])) >= 0.01 or abs(num(a["venta"]) - num(n["venta"])) >= 0.01
        cambio_vendedor = normalizar(a["vendedor"] or "") != normalizar(n["vendedor"] or "")
        if cambio_monto or cambio_vendedor:
            cambios.append((ref, "vendedor" if cambio_vendedor and not cambio_monto else "monto", a["vendedor"], n["vendedor"],
                            num(a["profit"]), num(n["profit"]), num(a["venta"]), num(n["venta"]), n["cliente_servicio"], n["fecha"]))
    if anteriores:  # en la primera carga no tiene sentido marcar todo como "nuevo"
        for ref, n in nuevos.items():
            if ref not in anteriores:
                cambios.append((ref, "nuevo", None, n["vendedor"], None, num(n["profit"]), None, num(n["venta"]), n["cliente_servicio"], n["fecha"]))
    if cambios:
        cur.executemany(
            "INSERT INTO reporte_bookings_cambios (referencia, tipo, vendedor_antes, vendedor_despues, profit_antes, "
            "profit_despues, venta_antes, venta_despues, cliente, fecha_booking) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            cambios,
        )


def ejecutar_generacion_reporte(fecha_inicio, fecha_fin):
    """Descarga bookings de CargoLink y reemplaza reporte_bookings solo para
    el rango [fecha_inicio, fecha_fin] — lo que ya existe fuera de ese rango
    (ej. años anteriores cargados una sola vez) no se toca.
    Regresa (ok: bool, mensaje: str, detalle: str|None)."""
    try:
        bookings = descargar_bookings_cargolink(fecha_inicio, fecha_fin)
    except Exception as e:
        return False, "Error al generar el reporte.", str(e)[:1500]

    if not bookings:
        return False, "CargoLink no devolvió bookings para ese rango de fechas.", None

    columnas = ["mes", "vendedor", "referencia", "fecha", "ejecutivo", "venta_por", "cliente_servicio", "venta", "profit", "margen"]
    TAMANO_LOTE = 500

    db = get_db()
    cur = db.cursor()
    # Registro de cambios: antes de reemplazar el rango se compara lo que
    # había contra lo que llega de CargoLink y se guarda qué booking
    # desapareció, apareció, cambió de profit/venta o de vendedor — para
    # poder explicar después por qué bajó o subió el profit de alguien.
    try:
        registrar_cambios_bookings(cur, fecha_inicio, fecha_fin, bookings)
    except Exception as e:
        print(f"Aviso: no se pudo registrar el historial de cambios de bookings ({e}).")
        db.rollback()
        cur = db.cursor()
    cur.execute(
        "DELETE FROM reporte_bookings WHERE fecha >= %s AND fecha < (%s::date + interval '1 day')",
        (fecha_inicio, fecha_fin),
    )
    for inicio in range(0, len(bookings), TAMANO_LOTE):
        lote = bookings[inicio:inicio + TAMANO_LOTE]
        placeholders = ", ".join(["(" + ", ".join(["%s"] * len(columnas)) + ")"] * len(lote))
        valores = [b[c] for b in lote for c in columnas]
        cur.execute(
            f"INSERT INTO reporte_bookings ({', '.join(columnas)}) VALUES {placeholders}",
            valores,
        )
    cur.execute(
        "INSERT INTO reporte_generaciones (fecha_inicio, fecha_fin) VALUES (%s, %s)",
        (fecha_inicio, fecha_fin),
    )
    db.commit()

    # Reporte de Clientes: además de los bookings, se actualiza
    # asignacion_de_clientes usando folio como llave — los folios que ya
    # existen se reemplazan con los datos frescos de CargoLink, y los que
    # no existían se agregan. Es un paso adicional: si falla, no se revierte
    # el reporte de bookings que ya se guardó arriba, solo se avisa.
    mensaje_clientes = ""
    try:
        clientes_crudos = descargar_reporte_clientes_cargolink()
        # Sin folio (0 o vacío) no se puede guardar: folio es la llave. En
        # CargoLink aparecen así registros que no son clientes reales (p.ej.
        # personal dado de alta en bloque el 11/11/2026) o clientes recién
        # creados que aún no tienen folio. Además, si un folio viniera
        # repetido, Postgres rechaza TODO el lote ("ON CONFLICT DO UPDATE
        # command cannot affect row a second time"): se deja una sola fila
        # por folio (la última que manda CargoLink).
        sin_folio = [c for c in clientes_crudos if str(c.get("folio") or "").strip() in ("", "0")]
        por_folio = {}
        for c in clientes_crudos:
            folio = str(c.get("folio") or "").strip()
            if folio not in ("", "0"):
                por_folio[folio] = c
        repetidos = len(clientes_crudos) - len(sin_folio) - len(por_folio)
        clientes = list(por_folio.values())
        columnas_clientes = [
            "folio", "razon_social", "vendedor", "desarrollador",
            "tipo_cliente", "fecha_creacion", "cant_booking", "fecha_ultimo_booking",
        ]
        for inicio in range(0, len(clientes), TAMANO_LOTE):
            lote = clientes[inicio:inicio + TAMANO_LOTE]
            placeholders = ", ".join(["(" + ", ".join(["%s"] * len(columnas_clientes)) + ")"] * len(lote))
            valores = [c[col] for c in lote for col in columnas_clientes]
            cur.execute(
                f"""
                INSERT INTO asignacion_de_clientes ({', '.join(columnas_clientes)})
                VALUES {placeholders}
                ON CONFLICT (folio) DO UPDATE SET
                    razon_social = EXCLUDED.razon_social,
                    vendedor = EXCLUDED.vendedor,
                    desarrollador = EXCLUDED.desarrollador,
                    tipo_cliente = EXCLUDED.tipo_cliente,
                    fecha_creacion = EXCLUDED.fecha_creacion,
                    cant_booking = EXCLUDED.cant_booking,
                    fecha_ultimo_booking = EXCLUDED.fecha_ultimo_booking
                """,
                valores,
            )
        db.commit()
        mensaje_clientes = f" Reporte de clientes actualizado ({len(clientes)} clientes)."
        if sin_folio:
            mensaje_clientes += f" Se omitieron {len(sin_folio)} registro(s) de CargoLink sin folio (no son clientes identificables)."
        if repetidos:
            mensaje_clientes += f" {repetidos} folio(s) venían repetidos y se guardaron una sola vez."
    except Exception as e:
        db.rollback()
        mensaje_clientes = f" Aviso: el reporte de bookings sí se guardó, pero el reporte de clientes falló ({str(e)[:300]})."

    db.close()

    return True, f"Reporte generado correctamente ({len(bookings)} bookings).{mensaje_clientes}", None


@app.route("/generar", methods=["POST"])
@login_required
def generar():
    es_admin = bool(permisos_frescos_usuario().get("es_admin"))
    if not es_admin and not usuario_puede_actualizar():
        flash("No tienes permiso para actualizar el reporte.")
        return redirect(url_for("dashboard_plazas_vendedores"))

    # Las fechas de inicio/fin solo las puede elegir un administrador; para
    # el resto (botón "Actualizar" en Información de Ventas) siempre se usa
    # el rango por default, sin importar lo que venga en el formulario.
    fecha_inicio = request.form.get("fecha_inicio", "").strip() if es_admin else ""
    fecha_fin = request.form.get("fecha_fin", "").strip() if es_admin else ""

    if fecha_inicio and not DATE_RE.match(fecha_inicio):
        session["resultado"] = {"ok": False, "mensaje": "Fecha de inicio inválida."}
        return redirect(url_for("dashboard"))
    if fecha_fin and not DATE_RE.match(fecha_fin):
        session["resultado"] = {"ok": False, "mensaje": "Fecha de fin inválida."}
        return redirect(url_for("dashboard"))

    now = datetime.now(TZ_LOCAL)
    fecha_inicio = fecha_inicio or f"{now.year}-01-01"
    fecha_fin = fecha_fin or now.strftime("%Y-%m-%d")

    ok, mensaje, detalle = ejecutar_generacion_reporte(fecha_inicio, fecha_fin)
    if es_admin:
        session["resultado"] = {"ok": ok, "mensaje": mensaje, "detalle": detalle}
        return redirect(url_for("dashboard"))
    flash(mensaje)
    return redirect(url_for("dashboard_plazas_vendedores"))


@app.route("/cron/generar-reporte", methods=["GET", "POST"])
@csrf.exempt
def cron_generar_reporte():
    cron_secret = os.environ.get("CRON_SECRET", "").strip()
    auth = request.headers.get("Authorization", "")
    if not cron_secret or not hmac.compare_digest(auth, f"Bearer {cron_secret}"):
        return {"ok": False, "error": "no autorizado"}, 401

    now = datetime.now(TZ_LOCAL)
    fecha_inicio = f"{now.year}-01-01"
    fecha_fin = now.strftime("%Y-%m-%d")

    ok, mensaje, detalle = ejecutar_generacion_reporte(fecha_inicio, fecha_fin)
    respuesta = {"ok": ok, "mensaje": mensaje, "fecha_inicio": fecha_inicio, "fecha_fin": fecha_fin}
    if detalle:
        respuesta["detalle"] = detalle
    return respuesta, (200 if ok else 500)


@app.route("/descargar")
@admin_required
def descargar():
    db = get_db()
    filas = db.execute(
        "SELECT mes, vendedor, referencia, fecha, ejecutivo, venta_por, cliente_servicio, venta, profit, margen "
        "FROM reporte_bookings ORDER BY fecha DESC"
    ).fetchall()
    db.close()
    if not filas:
        flash("Todavía no hay ningún reporte generado.")
        return redirect(url_for("dashboard"))

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Reporte Vendedores"
    encabezados = ["Referencia", "Fecha de creación", "Vendedor", "Ejecutivo", "Venta por", "Cliente servicio", "Venta", "Profit", "Margen"]
    ws.append(encabezados)
    for r in filas:
        ws.append([
            r["referencia"], r["fecha"].strftime("%Y-%m-%d %H:%M") if r["fecha"] else "", r["vendedor"],
            r["ejecutivo"], r["venta_por"], r["cliente_servicio"],
            float(r["venta"]), float(r["profit"]), float(r["margen"]),
        ])
    ws.freeze_panes = "A2"

    buffer = io.BytesIO()
    wb.save(buffer)
    buffer.seek(0)
    return send_file(
        buffer, as_attachment=True, download_name="Reporte_Vendedores.xlsx",
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


@app.route("/dashboard")
@login_required
def dashboard_plazas_vendedores():
    if not usuario_puede_ver_ventas():
        flash("No tienes permiso para ver Información de Ventas.")
        return redirect(url_for(primera_pagina_permitida()))

    datos = construir_datos_dashboard(plazas_permitidas_usuario(), vendedor_forzado_usuario(), vendedores_permitidos_usuario())
    if datos is None:
        if permisos_frescos_usuario().get("es_admin"):
            flash("Todavía no hay ningún reporte descargado. Genera uno primero en 'Reporte'.")
            return redirect(url_for("dashboard"))
        flash("Todavía no hay ningún reporte generado. Pídele a un administrador que genere uno.")
        return render_template("dashboard_plazas_vendedores.html", datos_json="null", datos=None)
    datos_json = json.dumps(datos).replace("</", "<\\/")
    return render_template("dashboard_plazas_vendedores.html", datos_json=datos_json, datos=datos)


def _agrupar_ventas(filas, campo):
    grupos = {}
    for f in filas:
        g = grupos.setdefault(f[campo], {"nombre": f[campo], "plaza": f.get("plaza"), "cant_book": 0, "venta": 0.0, "profit": 0.0, "ppto": 0.0})
        for k in ("cant_book", "venta", "profit", "ppto"):
            g[k] += f[k]
    for g in grupos.values():
        g["margen"] = g["profit"] / g["venta"] if g["venta"] else None
        g["alc"] = g["profit"] / g["ppto"] if g["ppto"] else None
    return sorted(grupos.values(), key=lambda g: g["venta"], reverse=True)


def cotizaciones_del_mes(anio, mes, plazas_permitidas=None, vendedores_permitidos=None):
    """Cotizaciones creadas en el mes, con su estatus calculado (ganada por
    booking aplicado, perdida, vencida o vigente) y quién la creó."""
    inicio = date(anio, mes, 1)
    fin = date(anio + (mes == 12), mes % 12 + 1, 1)
    hoy = datetime.now(TZ_LOCAL).date()
    db = get_db()
    plaza_por_vendedor = {
        normalizar(r["vendedor"]): r["plaza"] for r in db.execute("SELECT vendedor, plaza FROM catalogo_vendedores")
    }
    filas = db.execute("""
        SELECT co.id_cotizacion, co.fecha_creacion, co.fecha_vencimiento, co.estatus, co.profit_estimado,
               COALESCE(ac.razon_social, co.cliente_prospecto, 'Sin cliente') AS cliente,
               ac.vendedor AS cliente_vendedor, (co.cliente_folio IS NULL) AS es_prospecto,
               COALESCE(NULLIF(f.nombre_firma, ''), NULLIF(crp.vendedor_asociado, ''), NULLIF(crp.desarrollador_asociado, ''), cu.email, 'Sin creador') AS creador,
               EXISTS (SELECT 1 FROM crm_cotizacion_bookings cb WHERE cb.cotizacion_id = co.id) AS ganada
        FROM crm_cotizaciones co
        LEFT JOIN asignacion_de_clientes ac ON ac.folio = co.cliente_folio
        LEFT JOIN crm_firmas f ON f.user_id = co.creado_por_user_id
        LEFT JOIN auth.users cu ON cu.id = co.creado_por_user_id
        LEFT JOIN app_user_permissions crp ON crp.user_id = co.creado_por_user_id
        WHERE co.fecha_creacion >= %s AND co.fecha_creacion < %s
    """, (inicio, fin)).fetchall()
    db.close()
    vendedores_norm = {normalizar(v) for v in vendedores_permitidos} if vendedores_permitidos is not None else None
    resultado = []
    for r in filas:
        vkey = normalizar(r["cliente_vendedor"]) if r["cliente_vendedor"] else None
        if plazas_permitidas is not None and vkey and plaza_por_vendedor.get(vkey, "#N/D") not in plazas_permitidas:
            continue
        if vendedores_norm is not None and vkey and vkey not in vendedores_norm:
            continue
        if r["ganada"]:
            estado = "ganada"
        elif r["estatus"] == "perdida":
            estado = "perdida"
        elif r["fecha_vencimiento"] and r["fecha_vencimiento"] < hoy:
            estado = "vencida"
        else:
            estado = "vigente"
        resultado.append({**r, "estado": estado, "creador": (r["creador"] or "").split("@")[0]})
    return resultado


def _mes_desplazado(mes, n):
    idx = int(mes[:4]) * 12 + int(mes[5:7]) - 1 - n
    return f"{idx // 12:04d}-{idx % 12 + 1:02d}"


def analisis_reporte_ejecutivo(datos, mes, total, por_plaza, por_vendedor, cotizaciones, cot_totales):
    """Observaciones, riesgos, clientes nuevos y clientes por revisar del mes,
    calculados con reglas fijas sobre el historial de bookings (se recalcula
    solo cada mes, no es texto escrito a mano)."""
    import calendar
    plaza_por_vendedor = {f["vendedor"]: f["plaza"] for f in datos["filas"]}
    detalle = datos["detalle"]
    anio, num_mes = int(mes[:4]), int(mes[5:7])
    dias_mes = calendar.monthrange(anio, num_mes)[1]
    corte_txt = max((d["fecha"][:10] for d in detalle if d["mes"] <= mes), default=f"{mes}-01")
    fin_mes = date(anio, num_mes, dias_mes)
    corte = min(date.fromisoformat(corte_txt), fin_mes)
    es_mes_en_curso = corte < fin_mes
    dia_corte = corte.day if corte.strftime("%Y-%m") == mes else dias_mes

    meses_previos = [_mes_desplazado(mes, n) for n in range(1, 7)]
    meses_12 = [_mes_desplazado(mes, n) for n in range(0, 12)]

    # ---- historial por cliente ----
    clientes = {}
    for d in detalle:
        nombre = d["cliente_servicio"]
        if not nombre or d["mes"] > mes:
            continue
        c = clientes.setdefault(nombre, {"nombre": nombre, "por_mes": {}, "primer_mes": d["mes"], "primera": d["fecha"], "ultima": "", "vendedor": d["vendedor"]})
        m = c["por_mes"].setdefault(d["mes"], {"cant": 0, "venta": 0.0, "profit": 0.0})
        m["cant"] += 1
        m["venta"] += d["venta"]
        m["profit"] += d["profit"]
        c["primer_mes"] = min(c["primer_mes"], d["mes"])
        c["primera"] = min(c["primera"], d["fecha"])
        if d["fecha"] > c["ultima"]:
            c["ultima"], c["vendedor"] = d["fecha"], d["vendedor"]
    profit_12_total = sum(m["profit"] for c in clientes.values() for k, m in c["por_mes"].items() if k in meses_12) or 1
    ranking_12 = sorted(clientes.values(), key=lambda c: -sum(m["profit"] for k, m in c["por_mes"].items() if k in meses_12))
    posicion_12 = {c["nombre"]: i + 1 for i, c in enumerate(ranking_12)}

    hay_historia = datos["meses"] and datos["meses"][0] <= _mes_desplazado(mes, 3)
    nuevos = []
    revisar = []
    for c in clientes.values():
        actual = c["por_mes"].get(mes, {"cant": 0, "venta": 0.0, "profit": 0.0})
        plaza = plaza_por_vendedor.get(c["vendedor"], "#N/D")
        if c["primer_mes"] == mes and hay_historia:
            nuevos.append({"nombre": c["nombre"], "plaza": plaza, "vendedor": c["vendedor"], **actual,
                           "primera": c["primera"][:10]})
            continue
        activos = [k for k in meses_previos if k in c["por_mes"]]
        if len(activos) < 3:
            continue
        prom = sum(c["por_mes"][k]["cant"] for k in activos) / 6
        profit_12 = sum(m["profit"] for k, m in c["por_mes"].items() if k in meses_12)
        ultima = date.fromisoformat(c["ultima"][:10])
        dias_sin = (corte - ultima).days
        esperado = prom * dia_corte / dias_mes
        motivo = None
        if dias_sin >= 30:
            motivo = f"Sin carga desde hace {dias_sin} días"
        elif prom >= 3 and actual["cant"] < esperado * 0.4:
            motivo = f"Caída de carga: {actual['cant']} booking(s) contra ~{esperado:.0f} esperados a la fecha"
        if not motivo:
            continue
        pos = posicion_12.get(c["nombre"])
        razones = [f"compró {len(activos)} de los últimos 6 meses", f"promedio {prom:.1f} bookings/mes",
                   f"{profit_12 / profit_12_total * 100:.1f}% del profit de los últimos 12 meses"]
        if pos and pos <= 25:
            razones.insert(0, f"top {pos} en profit de los últimos 12 meses")
        revisar.append({"nombre": c["nombre"], "plaza": plaza, "vendedor": c["vendedor"], "motivo": motivo,
                        "ultima": c["ultima"][:10], "dias_sin": dias_sin, "prom": prom, "profit_12": profit_12,
                        "profit_mes_prom": profit_12 / 12, "por_que": "; ".join(razones).capitalize() + "."})
    nuevos.sort(key=lambda c: -c["profit"])
    revisar.sort(key=lambda c: -c["profit_12"])

    # ---- comparativos ----
    def acumulado(mes_x, hasta_dia):
        sel = [d for d in detalle if d["mes"] == mes_x and int(d["fecha"][8:10]) <= hasta_dia]
        return {"cant": len(sel), "venta": sum(d["venta"] for d in sel), "profit": sum(d["profit"] for d in sel)}
    hoy_acum = acumulado(mes, dia_corte)
    mes_ant = acumulado(_mes_desplazado(mes, 1), dia_corte)
    anio_ant = acumulado(_mes_desplazado(mes, 12), dia_corte)
    margen_prev = [
        sum(d["profit"] for d in detalle if d["mes"] == k) / (sum(d["venta"] for d in detalle if d["mes"] == k) or 1)
        for k in meses_previos if any(d["mes"] == k for d in detalle)
    ]
    margen_prom_prev = sum(margen_prev) / len(margen_prev) if margen_prev else None

    def variacion(a, b):
        return (a - b) / abs(b) if b else None

    observaciones = []
    if es_mes_en_curso:
        proy = total["profit"] / dia_corte * dias_mes if dia_corte else 0
        texto = f"Con {dia_corte} de {dias_mes} días transcurridos, el profit va en ${total['profit']:,.0f}; a este ritmo cerraría el mes en ~${proy:,.0f}"
        if total["ppto"]:
            texto += f", {proy / total['ppto'] * 100:.0f}% del presupuesto (${total['ppto']:,.0f})."
            tono = "bien" if proy >= total["ppto"] else ("alerta" if proy >= total["ppto"] * 0.85 else "riesgo")
        else:
            texto += "."
            tono = "info"
        observaciones.append((tono, texto))
    elif total["ppto"]:
        observaciones.append(("bien" if total["profit"] >= total["ppto"] else "riesgo",
                              f"El mes cerró con ${total['profit']:,.0f} de profit, {total['profit'] / total['ppto'] * 100:.0f}% del presupuesto."))
    v_ant = variacion(hoy_acum["profit"], mes_ant["profit"])
    v_anio = variacion(hoy_acum["profit"], anio_ant["profit"])
    comp = []
    if v_ant is not None:
        comp.append(f"{abs(v_ant) * 100:.0f}% {'arriba' if v_ant >= 0 else 'abajo'} del mes anterior (${mes_ant['profit']:,.0f})")
    if v_anio is not None:
        comp.append(f"{abs(v_anio) * 100:.0f}% {'arriba' if v_anio >= 0 else 'abajo'} del mismo mes del año pasado (${anio_ant['profit']:,.0f})")
    if comp:
        signos = [v for v in (v_ant, v_anio) if v is not None]
        tono = "bien" if all(v >= 0 for v in signos) else ("riesgo" if all(v < 0 for v in signos) else "alerta")
        observaciones.append((tono, f"Al mismo corte (día {dia_corte}), el profit va {' y '.join(comp)}."))
    if total["margen"] is not None and margen_prom_prev:
        dif_pts = (total["margen"] - margen_prom_prev) * 100
        if abs(dif_pts) >= 1:
            observaciones.append(("bien" if dif_pts > 0 else "alerta",
                                  f"El margen del mes ({total['margen'] * 100:.1f}%) está {abs(dif_pts):.1f} puntos {'arriba' if dif_pts > 0 else 'abajo'} del promedio de los 6 meses anteriores ({margen_prom_prev * 100:.1f}%)."))
    arriba = [p for p in por_plaza if p["alc"] is not None and p["alc"] >= 1]
    if arriba:
        observaciones.append(("bien", "Plazas arriba del presupuesto: " + ", ".join(f"{p['nombre']} ({p['alc'] * 100:.0f}%)" for p in arriba) + "."))
    top_v = [v for v in por_vendedor if v["alc"] is not None and v["alc"] >= 1.2 and v["profit"] > 5000][:4]
    if top_v:
        observaciones.append(("bien", "Vendedores destacados (más de 120% de su presupuesto): " + ", ".join(f"{v['nombre'].title()} ({v['alc'] * 100:.0f}%)" for v in top_v) + "."))
    if nuevos:
        observaciones.append(("bien", f"Se activaron {len(nuevos)} cliente(s) nuevo(s) este mes, con {sum(c['cant'] for c in nuevos)} bookings y ${sum(c['profit'] for c in nuevos):,.0f} de profit."))
    n_cot = len(cotizaciones)
    if n_cot:
        conv = cot_totales["ganada"] / n_cot
        observaciones.append(("info" if conv >= 0.15 else "alerta",
                              f"Se crearon {n_cot} cotizaciones; {cot_totales['ganada']} ya tienen booking ({conv * 100:.1f}% de conversión) y {cot_totales['vencida']} vencieron sin respuesta."))

    # ---- riesgos ----
    riesgos = []
    clientes_mes = sorted(((c["nombre"], c["por_mes"].get(mes, {}).get("profit", 0.0)) for c in clientes.values()), key=lambda x: -x[1])
    if total["profit"] > 0 and clientes_mes:
        top1 = clientes_mes[0]
        top5 = sum(p for _, p in clientes_mes[:5])
        if top1[1] / total["profit"] >= 0.12:
            riesgos.append(f"Concentración: {top1[0]} aporta el {top1[1] / total['profit'] * 100:.0f}% del profit del mes; los 5 principales clientes suman el {top5 / total['profit'] * 100:.0f}%.")
    if revisar:
        en_riesgo = sum(c["profit_mes_prom"] for c in revisar)
        riesgos.append(f"{len(revisar)} cliente(s) recurrente(s) sin carga o con caída fuerte; representan ~${en_riesgo:,.0f} de profit promedio al mes.")
    bajos = [p for p in por_plaza if p["alc"] is not None and p["alc"] < 0.6 and p["ppto"] >= 5000]
    if bajos:
        riesgos.append("Plazas por debajo del 60% de su presupuesto: " + ", ".join(f"{p['nombre']} ({p['alc'] * 100:.0f}%)" for p in bajos) + ".")
    sin_venta = [v["nombre"] for v in por_vendedor if v["venta"] == 0 and v["ppto"] > 0]
    if sin_venta:
        riesgos.append(f"{len(sin_venta)} vendedor(es) con presupuesto y sin venta en el mes: " + ", ".join(n.title() for n in sin_venta[:6]) + ("…" if len(sin_venta) > 6 else "") + ".")
    detalle_mes = [d for d in detalle if d["mes"] == mes]
    negativos = [d for d in detalle_mes if d["profit"] < 0]
    if negativos:
        riesgos.append(f"{len(negativos)} booking(s) con profit negativo por ${sum(d['profit'] for d in negativos):,.0f}; revisar costos o facturación.")
    ceros = [d for d in detalle_mes if d["profit"] == 0]
    if ceros:
        riesgos.append(f"{len(ceros)} booking(s) en 0 ({len(ceros) / (len(detalle_mes) or 1) * 100:.0f}% del mes) pendientes de capturar venta o costo.")
    bajo_margen = [v for v in por_vendedor if v["margen"] is not None and v["margen"] < 0.08 and v["venta"] >= 50000]
    if bajo_margen:
        riesgos.append("Margen bajo (menos de 8%) con volumen alto: " + ", ".join(f"{v['nombre'].title()} ({v['margen'] * 100:.1f}%)" for v in bajo_margen) + ".")
    if n_cot and cot_totales["vencida"] / n_cot >= 0.25:
        riesgos.append(f"El {cot_totales['vencida'] / n_cot * 100:.0f}% de las cotizaciones del mes vencieron sin respuesta: falta seguimiento comercial.")

    return {"observaciones": observaciones, "riesgos": riesgos, "nuevos": nuevos, "revisar": revisar[:25],
            "total_revisar": len(revisar), "corte": corte, "es_mes_en_curso": es_mes_en_curso}


def contexto_reporte_ejecutivo(mes=None, plazas_permitidas=None, vendedor_forzado=None, vendedores_permitidos=None):
    """Todos los datos del reporte ejecutivo del mes (lo usan la vista web y
    el envío semanal por correo). None si todavía no hay reporte de bookings."""
    datos = construir_datos_dashboard(plazas_permitidas, vendedor_forzado, vendedores_permitidos)
    if datos is None:
        return None
    if mes not in datos["meses"]:
        mes = datos["mes_actual"]
    anio, num_mes = int(mes[:4]), int(mes[5:7])

    filas = [f for f in datos["filas"] if f["mes"] == mes]
    total = _agrupar_ventas([{**f, "todo": "Total"} for f in filas], "todo")
    total = total[0] if total else {"cant_book": 0, "venta": 0.0, "profit": 0.0, "ppto": 0.0, "margen": None, "alc": None}
    por_plaza = _agrupar_ventas(filas, "plaza")
    por_vendedor = _agrupar_ventas(filas, "vendedor")
    plaza_vendedor = [
        {**p, "vendedores": [v for v in por_vendedor if v["plaza"] == p["nombre"]]} for p in por_plaza
    ]
    por_customer = _agrupar_ventas([f for f in datos["filas_desarrolladores"] if f["mes"] == mes], "desarrollador")

    detalle = [d for d in datos["detalle"] if d["mes"] == mes]
    bookings_cero = sorted([d for d in detalle if d["profit"] == 0], key=lambda d: d["fecha"])
    clientes = {}
    for d in detalle:
        c = clientes.setdefault(d["cliente_servicio"] or "Sin cliente", {"nombre": d["cliente_servicio"] or "Sin cliente", "cant_book": 0, "venta": 0.0, "profit": 0.0, "vendedores": set()})
        c["cant_book"] += 1
        c["venta"] += d["venta"]
        c["profit"] += d["profit"]
        c["vendedores"].add(d["vendedor"])
    por_cliente = sorted(clientes.values(), key=lambda c: (c["cant_book"], c["venta"]), reverse=True)
    for c in por_cliente:
        c["vendedores"] = ", ".join(sorted(v for v in c["vendedores"] if v))

    cotizaciones = cotizaciones_del_mes(anio, num_mes, plazas_permitidas, vendedores_permitidos)
    estados = ["vigente", "ganada", "perdida", "vencida"]
    cot_totales = {e: sum(1 for c in cotizaciones if c["estado"] == e) for e in estados}
    por_creador = {}
    for c in cotizaciones:
        g = por_creador.setdefault(c["creador"], {"nombre": c["creador"], "total": 0, "prospectos": 0, "profit": 0.0, **{e: 0 for e in estados}})
        g["total"] += 1
        g[c["estado"]] += 1
        g["prospectos"] += 1 if c["es_prospecto"] else 0
        g["profit"] += float(c["profit_estimado"] or 0)
    por_creador = sorted(por_creador.values(), key=lambda g: g["total"], reverse=True)
    clientes_cotizados = {}
    for c in cotizaciones:
        g = clientes_cotizados.setdefault(c["cliente"], {"nombre": c["cliente"], "total": 0, "ganada": 0, "prospecto": c["es_prospecto"]})
        g["total"] += 1
        g["ganada"] += 1 if c["estado"] == "ganada" else 0
    top_cotizados = sorted(clientes_cotizados.values(), key=lambda g: g["total"], reverse=True)[:15]

    analisis = analisis_reporte_ejecutivo(datos, mes, total, por_plaza, por_vendedor, cotizaciones, cot_totales)
    return dict(
        datos=datos, mes=mes, analisis=analisis, mes_nombre=f"{MESES_ES[num_mes - 1]} {anio}",
        total=total, por_plaza=por_plaza, plaza_vendedor=plaza_vendedor, por_vendedor=por_vendedor,
        por_customer=por_customer, bookings_cero=bookings_cero, por_cliente=por_cliente,
        cotizaciones=cotizaciones, cot_totales=cot_totales, por_creador=por_creador, top_cotizados=top_cotizados,
        cot_profit=sum(float(c["profit_estimado"] or 0) for c in cotizaciones),
        generado=datetime.now(TZ_LOCAL).strftime("%d/%m/%Y %H:%M"),
    )


@app.route("/ventas/reporte-ejecutivo")
@login_required
def ventas_reporte_ejecutivo():
    """Reporte ejecutivo del mes: venta, por plaza, por plaza/vendedor,
    ranking de vendedores, Customer, bookings en 0, bookings por cliente,
    cotizaciones acumuladas y análisis (observaciones, riesgos, clientes)."""
    if not usuario_puede_ver_ventas():
        flash("No tienes permiso para ver Información de Ventas.")
        return redirect(url_for(primera_pagina_permitida()))
    ctx = contexto_reporte_ejecutivo(
        request.args.get("mes"), plazas_permitidas_usuario(), vendedor_forzado_usuario(), vendedores_permitidos_usuario()
    )
    if ctx is None:
        flash("Todavía no hay ningún reporte generado.")
        return redirect(url_for("dashboard_plazas_vendedores"))
    return render_template("ventas_reporte_ejecutivo.html", **ctx)


# Envío semanal (lunes 8:00 AM hora de México) del reporte ejecutivo en PDF.
CORREOS_REPORTE_EJECUTIVO = [
    "ramon.villanueva@av2logistics.com",
    "armando.villanueva@av2logistics.com",
    "salvador.garciap@av2logistics.com",
    "alfredo.villebardet@av2logistics.com",
    "avillanueva@av2logistics.com",
]


REMITENTE_REPORTE_EJECUTIVO = ("Ventas@av2logistics.com", "AV2 Ventas")


def generar_pdf_reporte_ejecutivo(ctx):
    html = render_template("ventas_reporte_ejecutivo_pdf.html", **ctx)
    buffer = io.BytesIO()
    resultado = pisa.CreatePDF(src=html, dest=buffer, encoding="utf-8")
    return None if resultado.err else buffer.getvalue()


def enviar_reporte_ejecutivo(destinatarios=None):
    """Arma el reporte ejecutivo (sin restricción de plazas) y lo manda por
    correo con el PDF adjunto. Los primeros 7 días del mes reporta el mes
    anterior ya cerrado; el resto, el mes en curso."""
    hoy = datetime.now(TZ_LOCAL).date()
    mes = (hoy.replace(day=1) - timedelta(days=1)).strftime("%Y-%m") if hoy.day <= 7 else hoy.strftime("%Y-%m")
    ctx = contexto_reporte_ejecutivo(mes)
    if ctx is None:
        return False, "No hay reporte de bookings generado."
    pdf = generar_pdf_reporte_ejecutivo(ctx)
    if pdf is None:
        return False, "No se pudo generar el PDF."
    destinatarios = destinatarios or CORREOS_REPORTE_EJECUTIVO
    cuerpo = render_template("ventas_reporte_ejecutivo_correo.html", **ctx)
    enviar_correo_smtp(
        destinatarios[0], f"Reporte ejecutivo de ventas · {ctx['mes_nombre']} · corte {ctx['generado'][:10]}", cuerpo,
        adjuntos=[(f"Reporte_ejecutivo_ventas_{ctx['mes']}.pdf", pdf)], cc=destinatarios[1:],
        remitente=REMITENTE_REPORTE_EJECUTIVO,
    )
    return True, f"Enviado a {len(destinatarios)} destinatario(s) ({ctx['mes_nombre']})."


@app.route("/cron/reporte-ejecutivo", methods=["GET", "POST"])
@csrf.exempt
def cron_reporte_ejecutivo():
    cron_secret = os.environ.get("CRON_SECRET", "").strip()
    auth = request.headers.get("Authorization", "")
    if not cron_secret or not hmac.compare_digest(auth, f"Bearer {cron_secret}"):
        return {"ok": False, "error": "no autorizado"}, 401
    try:
        ok, mensaje = enviar_reporte_ejecutivo()
    except Exception as e:
        app.logger.exception("Falló el envío del reporte ejecutivo")
        return {"ok": False, "error": str(e)}, 500
    return {"ok": ok, "mensaje": mensaje}, (200 if ok else 500)


@app.route("/venta-diaria")
@login_required
def venta_diaria():
    if not usuario_puede_ver_ventas():
        flash("No tienes permiso para ver Información de Ventas.")
        return redirect(url_for(primera_pagina_permitida()))

    datos = construir_datos_venta_diaria(plazas_permitidas_usuario(), vendedor_forzado_usuario(), vendedores_permitidos_usuario())
    if datos is None:
        if permisos_frescos_usuario().get("es_admin"):
            flash("Todavía no hay ningún reporte descargado. Genera uno primero en 'Reporte'.")
            return redirect(url_for("dashboard"))
        flash("Todavía no hay ningún reporte generado. Pídele a un administrador que genere uno.")
        return render_template("venta_diaria.html", datos_json="null", datos=None)
    datos_json = json.dumps(datos).replace("</", "<\\/")
    return render_template("venta_diaria.html", datos_json=datos_json, datos=datos)


def construir_filas_reportes(plazas_permitidas=None, vendedor_forzado=None, vendedores_permitidos=None):
    """Un registro liviano por booking (usado por /reportes y
    /reportes/por-vendedor) para que todo el filtrado y las sumas se hagan
    en el navegador, igual que en /dashboard."""
    db = get_db()

    plaza_por_vendedor = {}
    for r in db.execute("SELECT vendedor, plaza FROM catalogo_vendedores"):
        plaza_por_vendedor[normalizar(r["vendedor"])] = r["plaza"]

    bookings = db.execute(
        "SELECT fecha, vendedor, ejecutivo, referencia, venta_por, cliente_servicio, venta, profit FROM reporte_bookings ORDER BY fecha"
    ).fetchall()
    db.close()

    vendedor_forzado_norm = normalizar(vendedor_forzado) if vendedor_forzado else None
    vendedores_permitidos_norm = {normalizar(v) for v in vendedores_permitidos} if vendedores_permitidos is not None else None
    filas = []
    for r in bookings:
        fecha = r["fecha"]
        if fecha is None:
            continue
        vkey = normalizar(r["vendedor"])
        plaza = plaza_por_vendedor.get(vkey, "#N/D")
        if plazas_permitidas is not None and plaza not in plazas_permitidas:
            continue
        if vendedor_forzado_norm is not None and vkey != vendedor_forzado_norm:
            continue
        if vendedores_permitidos_norm is not None and vkey not in vendedores_permitidos_norm:
            continue
        filas.append({
            "fecha": fecha.astimezone(TZ_LOCAL).strftime("%Y-%m-%d"),
            "mes": fecha.astimezone(TZ_LOCAL).strftime("%Y-%m"),
            "plaza": plaza,
            "vendedor": r["vendedor"] or "#N/D",
            "cliente": r["cliente_servicio"] or "Sin cliente",
            "tipo": r["venta_por"] or "Sin tipo",
            "ejecutivo": normalizar(r["ejecutivo"]),
            "tipoServicio": extraer_tipo_servicio(r["referencia"]),
            "venta": round(float(r["venta"]), 2),
            "profit": round(float(r["profit"]), 2),
        })
    return filas


def construir_presupuesto_mensual(plazas_permitidas=None, vendedor_forzado=None, vendedores_permitidos=None):
    """Suma de presupuesto por mes (mismo criterio que la tabla Venta por
    Plaza del Dashboard: presupuesto por vendedor, filtrado por plaza),
    para comparar Venta vs Presupuesto en /reportes."""
    db = get_db()
    plaza_por_vendedor = {}
    for r in db.execute("SELECT vendedor, plaza FROM catalogo_vendedores"):
        plaza_por_vendedor[normalizar(r["vendedor"])] = r["plaza"]

    vendedor_forzado_norm = normalizar(vendedor_forzado) if vendedor_forzado else None
    vendedores_permitidos_norm = {normalizar(v) for v in vendedores_permitidos} if vendedores_permitidos is not None else None
    totales = {}
    for r in db.execute("SELECT mes, vendedor, presupuesto FROM catalogo_presupuesto WHERE vendedor IS NOT NULL"):
        vkey = normalizar(r["vendedor"])
        plaza = plaza_por_vendedor.get(vkey, "#N/D")
        if plazas_permitidas is not None and plaza not in plazas_permitidas:
            continue
        if vendedor_forzado_norm is not None and vkey != vendedor_forzado_norm:
            continue
        if vendedores_permitidos_norm is not None and vkey not in vendedores_permitidos_norm:
            continue
        totales[r["mes"]] = totales.get(r["mes"], 0.0) + float(r["presupuesto"])
    db.close()
    return [{"mes": mes, "ppto": round(v, 2)} for mes, v in sorted(totales.items())]


def construir_operaciones_aereas(plazas_permitidas=None, vendedor_forzado=None, vendedores_permitidos=None):
    """Bookings de tipo AE (Aéreo Exportación) o AI (Aéreo Importación) —
    identificados por el tercer segmento de la referencia, igual que
    extraer_tipo_servicio — para Reportes → Reportes Aéreos. Mismo filtro de
    plaza/"solo su información" que el resto de Reportes."""
    db = get_db()
    plaza_por_vendedor = {
        normalizar(r["vendedor"]): r["plaza"] for r in db.execute("SELECT vendedor, plaza FROM catalogo_vendedores")
    }
    bookings = db.execute(
        "SELECT referencia, fecha, vendedor, ejecutivo, venta_por, cliente_servicio, venta, profit "
        "FROM reporte_bookings ORDER BY fecha"
    ).fetchall()
    db.close()

    vendedor_forzado_norm = normalizar(vendedor_forzado) if vendedor_forzado else None
    vendedores_permitidos_norm = {normalizar(v) for v in vendedores_permitidos} if vendedores_permitidos is not None else None
    filas = []
    for r in bookings:
        tipo = extraer_tipo_servicio(r["referencia"])
        if tipo not in ("AE", "AI"):
            continue
        fecha = r["fecha"]
        if fecha is None:
            continue
        vkey = normalizar(r["vendedor"])
        plaza = plaza_por_vendedor.get(vkey, "#N/D")
        if plazas_permitidas is not None and plaza not in plazas_permitidas:
            continue
        if vendedor_forzado_norm is not None and vkey != vendedor_forzado_norm:
            continue
        if vendedores_permitidos_norm is not None and vkey not in vendedores_permitidos_norm:
            continue
        venta = round(float(r["venta"]), 2)
        profit = round(float(r["profit"]), 2)
        filas.append({
            "referencia": r["referencia"] or "",
            "fecha": fecha.astimezone(TZ_LOCAL).strftime("%Y-%m-%d"),
            "mes": fecha.astimezone(TZ_LOCAL).strftime("%Y-%m"),
            "tipo": tipo,
            "plaza": plaza,
            "vendedor": r["vendedor"] or "#N/D",
            "ejecutivo": r["ejecutivo"] or "",
            "cliente": r["cliente_servicio"] or "Sin cliente",
            "ventaPor": r["venta_por"] or "Sin tipo",
            "venta": venta,
            "profit": profit,
            "margen": round(profit / venta, 4) if venta else 0,
        })
    return filas


@app.route("/reportes")
@reportes_required
def reportes_graficas():
    plazas_permitidas = plazas_permitidas_usuario()
    vendedor_forzado = vendedor_forzado_usuario()
    vendedores_permitidos = vendedores_permitidos_usuario()
    filas = construir_filas_reportes(plazas_permitidas, vendedor_forzado, vendedores_permitidos)
    presupuesto_mensual = construir_presupuesto_mensual(plazas_permitidas, vendedor_forzado, vendedores_permitidos)
    datos_json = json.dumps(filas).replace("</", "<\\/")
    presupuesto_json = json.dumps(presupuesto_mensual).replace("</", "<\\/")
    return render_template(
        "reportes.html", datos_json=datos_json, presupuesto_json=presupuesto_json, hay_datos=len(filas) > 0,
        puede_ver_profit_anual=puede_ver_profit_2025_vs_2026(),
    )


# Reporte restringido: clientes con profit en 2025 que en 2026 no han cargado.
USUARIOS_PROFIT_2025_VS_2026 = {
    "armando.villanueva@av2logistics.com",
    "ramonf.villanueva@gmail.com", "ramon.villanueva@av2logistics.com",
    "salvador.garciap@av2logistics.com", "salvadorgarciap@av2logistics.com",  # su usuario en el sistema no lleva punto
}


def puede_ver_profit_2025_vs_2026():
    return (session.get("usuario") or "").strip().lower() in USUARIOS_PROFIT_2025_VS_2026


def clientes_profit_2025_sin_2026():
    """Clientes con profit en 2025 (reporte_bookings) y sin ningún booking en
    2026, con su profit mes a mes de 2025, plaza y vendedor de su último booking."""
    db = get_db()
    plaza_por_vendedor = {normalizar(r["vendedor"]): r["plaza"] for r in db.execute("SELECT vendedor, plaza FROM catalogo_vendedores")}
    filas = db.execute("""
        WITH anio25 AS (
            SELECT upper(trim(cliente_servicio)) AS clave, min(cliente_servicio) AS cliente,
                   extract(month FROM fecha)::int AS mes, sum(profit) AS profit, sum(venta) AS venta, count(*) AS book,
                   array_agg(DISTINCT vendedor) AS vendedores_mes
            FROM reporte_bookings
            WHERE fecha >= '2025-01-01' AND fecha < '2026-01-01' AND coalesce(trim(cliente_servicio), '') <> ''
            GROUP BY 1, 3
        ),
        con_2026 AS (
            SELECT DISTINCT upper(trim(cliente_servicio)) AS clave FROM reporte_bookings WHERE fecha >= '2026-01-01'
        ),
        ultimo AS (
            SELECT DISTINCT ON (upper(trim(cliente_servicio))) upper(trim(cliente_servicio)) AS clave, vendedor, ejecutivo, fecha
            FROM reporte_bookings WHERE coalesce(trim(cliente_servicio), '') <> ''
            ORDER BY upper(trim(cliente_servicio)), fecha DESC
        )
        SELECT a.clave, min(a.cliente) AS cliente, a.mes, sum(a.profit) AS profit, sum(a.venta) AS venta, sum(a.book) AS book,
               max(a.vendedores_mes) AS vendedores_mes, u.vendedor, u.ejecutivo, u.fecha AS ultima,
               ac.vendedor AS vendedor_actual, ac.desarrollador AS customer_actual
        FROM anio25 a
        JOIN ultimo u ON u.clave = a.clave
        LEFT JOIN LATERAL (
            SELECT vendedor, desarrollador FROM asignacion_de_clientes x WHERE upper(trim(x.razon_social)) = a.clave LIMIT 1
        ) ac ON true
        WHERE a.clave NOT IN (SELECT clave FROM con_2026)
        GROUP BY a.clave, a.mes, u.vendedor, u.ejecutivo, u.fecha, ac.vendedor, ac.desarrollador
    """).fetchall()
    db.close()
    clientes = {}
    for r in filas:
        # Vendedor actual = el asignado hoy al cliente (si no tiene, el de su último booking).
        vendedor_actual = (r["vendedor_actual"] or r["vendedor"] or "").strip()
        c = clientes.setdefault(r["clave"], {
            "cliente": r["cliente"], "vendedor": vendedor_actual or "—",
            "customer": r["customer_actual"] or r["ejecutivo"] or "—",
            "plaza": plaza_por_vendedor.get(normalizar(vendedor_actual), "#N/D"),
            "ultima": r["ultima"].astimezone(TZ_LOCAL).date() if r["ultima"] else None,
            "profit_mes": [0.0] * 12, "otro_vendedor": [None] * 12, "venta": 0.0, "book": 0,
        })
        c["profit_mes"][r["mes"] - 1] += float(r["profit"] or 0)
        otros = sorted({v for v in (r["vendedores_mes"] or []) if v and normalizar(v) != normalizar(vendedor_actual)})
        if otros:
            c["otro_vendedor"][r["mes"] - 1] = ", ".join(otros)
        c["venta"] += float(r["venta"] or 0)
        c["book"] += r["book"]
    resultado = []
    for c in clientes.values():
        c["profit_2025"] = sum(c["profit_mes"])
        c["meses_activos"] = sum(1 for v in c["profit_mes"] if v)
        if c["profit_2025"] > 0:
            resultado.append(c)
    return sorted(resultado, key=lambda c: -c["profit_2025"])


@app.route("/reportes/profit-2025-vs-2026")
@login_required
def reportes_profit_2025_vs_2026():
    if not puede_ver_profit_2025_vs_2026():
        flash("No tienes permiso para ver este reporte.")
        return redirect(url_for(primera_pagina_permitida()))
    todos = clientes_profit_2025_sin_2026()
    plazas = sorted({c["plaza"] for c in todos})
    plaza = request.args.get("plaza", "")
    plaza = plaza if plaza in plazas else ""
    con_plaza = [c for c in todos if not plaza or c["plaza"] == plaza]
    vendedores = sorted({c["vendedor"] for c in con_plaza}, key=str.lower)
    vendedor = request.args.get("vendedor", "")
    vendedor = vendedor if vendedor in vendedores else ""
    clientes = [c for c in con_plaza if not vendedor or c["vendedor"] == vendedor]

    # Contexto: profit total 2025 vs 2026 (año a la fecha, mismo corte de día).
    hoy = datetime.now(TZ_LOCAL).date()
    db = get_db()
    comp = db.execute("""
        SELECT
          coalesce(sum(profit) FILTER (WHERE fecha >= '2025-01-01' AND fecha < %(corte25)s), 0) AS ytd25,
          coalesce(sum(profit) FILTER (WHERE fecha >= '2026-01-01' AND fecha < %(corte26)s), 0) AS ytd26,
          coalesce(sum(profit) FILTER (WHERE fecha >= '2025-01-01' AND fecha < '2026-01-01'), 0) AS total25
        FROM reporte_bookings
    """, {"corte25": date(2025, hoy.month, hoy.day) + timedelta(days=1), "corte26": hoy + timedelta(days=1)}).fetchone()
    db.close()
    comp = {k: float(v) for k, v in comp.items()}

    if request.args.get("exportar") == "excel":
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Profit 2025 sin carga 2026"
        ws.append(["Cliente", "Plaza", "Vendedor", "Customer", "Último booking"] + [f"{m.capitalize()} 2025" for m in _MESES_CORTOS] + ["Total 2025", "Profit 2026"])
        for c in clientes:
            ws.append([c["cliente"], c["plaza"], c["vendedor"], c["customer"], c["ultima"].isoformat() if c["ultima"] else ""]
                      + [round(v, 2) for v in c["profit_mes"]] + [round(c["profit_2025"], 2), 0])
        ws.freeze_panes = "B2"
        buffer = io.BytesIO()
        wb.save(buffer)
        buffer.seek(0)
        return send_file(buffer, as_attachment=True, download_name="Profit_2025_sin_carga_2026.xlsx",
                         mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")

    vista = "resumen" if request.args.get("vista") == "resumen" else "detalle"
    columnas_trimestre = [("T1", "Ene–Mar 2025"), ("T2", "Abr–Jun 2025"), ("T3", "Jul–Sep 2025"), ("T4", "Oct–Dic 2025")]
    arbol = arbol_plaza_vendedor_cliente(
        clientes, lambda c: f"T{(c['ultima'].month - 1) // 3 + 1}" if c["ultima"] else None, lambda c: c["profit_2025"],
        lambda c: c["plaza"], lambda c: c["vendedor"], lambda c: c["cliente"],
    ) if vista == "resumen" else None
    return render_template(
        "reportes_profit_2025_vs_2026.html", vista=vista, arbol=arbol, columnas_trimestre=columnas_trimestre,
        clientes=clientes, plazas=plazas, plaza=plaza, vendedores=vendedores,
        vendedor=vendedor, meses=_MESES_CORTOS, comp=comp, hoy=hoy,
        totales_mes=[sum(c["profit_mes"][i] for c in clientes) for i in range(12)],
    )


@app.route("/reportes/aereo")
@reportes_required
def reportes_aereo():
    plazas_permitidas = plazas_permitidas_usuario()
    vendedor_forzado = vendedor_forzado_usuario()
    filas = construir_operaciones_aereas(plazas_permitidas, vendedor_forzado, vendedores_permitidos_usuario())
    datos_json = json.dumps(filas).replace("</", "<\\/")
    return render_template("reportes_aereo.html", datos_json=datos_json, hay_datos=len(filas) > 0)


@app.route("/comisiones")
@login_required
def comisiones():
    if not usuario_puede_comisiones():
        flash("No tienes permiso para ver Comisiones.")
        return redirect(url_for("dashboard_plazas_vendedores"))

    db = get_db()
    folios_disponibles = db.execute(
        "SELECT DISTINCT folio, descripcion FROM comisiones_liquidacion_detalle WHERE folio >= 40 ORDER BY folio DESC"
    ).fetchall()

    folio_solicitado = request.args.get("folio", type=int)
    folio_actual = folio_solicitado or (folios_disponibles[0]["folio"] if folios_disponibles else None)

    filas = []
    descripcion = None
    reporte_por_booking = {}
    cobros_por_booking = {}
    if folio_actual is not None:
        filas = db.execute(
            "SELECT * FROM comisiones_liquidacion_detalle WHERE folio = %s ORDER BY booking", (folio_actual,)
        ).fetchall()
        if filas:
            descripcion = filas[0]["descripcion"]
            bookings = [f["booking"] for f in filas]
            for r in db.execute(
                "SELECT referencia, venta, margen, cliente_servicio, fecha, ejecutivo, venta_por "
                "FROM reporte_bookings WHERE referencia = ANY(%s)",
                (bookings,),
            ):
                reporte_por_booking[r["referencia"]] = {
                    "venta": float(r["venta"]),
                    "margen": float(r["margen"]),
                    "cliente": r["cliente_servicio"],
                    "fecha": r["fecha"].strftime("%Y-%m-%d") if r["fecha"] else None,
                    "ejecutivo": r["ejecutivo"],
                    "venta_por": r["venta_por"],
                }
            for r in db.execute(
                "SELECT referencia, folio_cobro, folio_factura, uuid, tipo_docto, tipo_referencia, cliente, "
                "fecha_factura, fecha_cobro, dias_diferencia, fecha_timbre, banco, moneda, subtotal, iva, "
                "descuento, retencion, total "
                "FROM comisiones_cobros_detalle WHERE referencia = ANY(%s) ORDER BY fecha_cobro",
                (bookings,),
            ):
                cobros_por_booking.setdefault(r["referencia"], []).append({
                    "folio_cobro": r["folio_cobro"],
                    "folio_factura": r["folio_factura"],
                    "uuid": r["uuid"],
                    "tipo_docto": r["tipo_docto"],
                    "tipo_referencia": r["tipo_referencia"],
                    "cliente": r["cliente"],
                    "fecha_factura": r["fecha_factura"].strftime("%Y-%m-%d") if r["fecha_factura"] else None,
                    "fecha_cobro": r["fecha_cobro"].strftime("%Y-%m-%d") if r["fecha_cobro"] else None,
                    "dias_diferencia": r["dias_diferencia"],
                    "fecha_timbre": r["fecha_timbre"],
                    "banco": r["banco"],
                    "moneda": r["moneda"],
                    "subtotal": float(r["subtotal"]),
                    "iva": float(r["iva"]),
                    "descuento": float(r["descuento"]),
                    "retencion": float(r["retencion"]),
                    "total": float(r["total"]),
                })

    cobros_cargados = 0
    if folio_actual is not None:
        cobros_cargados = db.execute(
            "SELECT count(*) AS n FROM comisiones_cobros_detalle WHERE folio = %s", (folio_actual,)
        ).fetchone()["n"]
    db.close()

    total_profit = sum(float(f["profit"]) for f in filas)
    total_vendedor = sum(float(f["total_vendedor"]) for f in filas)
    total_desarrollador = sum(float(f["total_desarrollador"]) for f in filas)
    total_venta = sum(reporte_por_booking.get(f["booking"], {}).get("venta") or 0.0 for f in filas)
    margen_total = (total_profit / total_venta) if total_venta else 0.0

    def agrupar(filas, campo_nombre, campo_total):
        grupos = {}
        for f in filas:
            nombre = f[campo_nombre] or "(sin nombre)"
            g = grupos.setdefault(nombre, {"nombre": nombre, "total": 0.0, "cant_book": 0, "venta": 0.0, "profit": 0.0})
            g["total"] += float(f[campo_total])
            g["cant_book"] += 1
            g["venta"] += reporte_por_booking.get(f["booking"], {}).get("venta") or 0.0
            g["profit"] += float(f["profit"])
        for g in grupos.values():
            g["margen"] = (g["profit"] / g["venta"]) if g["venta"] else None
        return sorted(grupos.values(), key=lambda g: g["total"], reverse=True)

    por_vendedor = agrupar(filas, "vendedor", "total_vendedor")
    por_desarrollador = agrupar(filas, "desarrollador", "total_desarrollador")

    filas_json = json.dumps([
        {
            "booking": f["booking"],
            "folio_cobro": f["folio_cobro"],
            "profit": float(f["profit"]),
            "venta": reporte_por_booking.get(f["booking"], {}).get("venta"),
            "margen": reporte_por_booking.get(f["booking"], {}).get("margen"),
            "cliente": reporte_por_booking.get(f["booking"], {}).get("cliente"),
            "fecha": reporte_por_booking.get(f["booking"], {}).get("fecha"),
            "ejecutivo": reporte_por_booking.get(f["booking"], {}).get("ejecutivo"),
            "venta_por": reporte_por_booking.get(f["booking"], {}).get("venta_por"),
            "cobros": cobros_por_booking.get(f["booking"], []),
            "vendedor": f["vendedor"],
            "pct_vendedor": float(f["pct_vendedor"]) if f["pct_vendedor"] is not None else None,
            "total_vendedor": float(f["total_vendedor"]),
            "desarrollador": f["desarrollador"],
            "pct_desarrollador": float(f["pct_desarrollador"]) if f["pct_desarrollador"] is not None else None,
            "total_desarrollador": float(f["total_desarrollador"]),
        }
        for f in filas
    ]).replace("</", "<\\/")

    folios_cargolink = []
    if permisos_frescos_usuario().get("es_admin"):
        try:
            folios_cargolink = listar_folios_liquidacion_cargolink()
        except RuntimeError as e:
            flash(f"No se pudo consultar la lista de folios en CargoLink: {e}")

    # Buscador "¿en qué folio se pagó este booking?": busca en TODOS los
    # folios cargados, sin importar cuál esté seleccionado arriba — a
    # diferencia de la tabla principal, que solo muestra el folio_actual.
    buscar_booking = (request.args.get("buscar_booking") or "").strip()
    resultados_busqueda_booking = None
    db = get_db()
    if buscar_booking:
        resultados_busqueda_booking = db.execute("""
            SELECT folio, descripcion, booking, folio_cobro, profit,
                   vendedor, pct_vendedor, total_vendedor,
                   desarrollador, pct_desarrollador, total_desarrollador
            FROM comisiones_liquidacion_detalle
            WHERE booking ILIKE %s
            ORDER BY folio DESC, booking
        """, (f"%{buscar_booking}%",)).fetchall()
    db.close()

    # Filtros del reporte "Bookings por periodo/oficina/vendedor" (ventana
    # emergente aparte, junto al buscador de booking) — catálogos para sus
    # selects; el resultado en sí se trae por AJAX vía comisiones_reporte_bookings.
    db = get_db()
    anios_disponibles = [
        r["anio"] for r in db.execute(
            "SELECT DISTINCT extract(year from fecha)::int AS anio FROM reporte_bookings "
            "WHERE fecha IS NOT NULL ORDER BY 1 DESC"
        ).fetchall()
    ]
    oficinas_disponibles = [
        r["plaza"] for r in db.execute(
            "SELECT DISTINCT plaza FROM catalogo_vendedores WHERE plaza IS NOT NULL ORDER BY 1"
        ).fetchall()
    ]
    # Los selects de Vendedor/Desarrollador se arman desde las liquidaciones
    # ya cargadas, NO desde el catálogo: así solo aparece quien de verdad
    # tiene registros que buscar (antes, alguien dado de alta en el catálogo
    # pero sin ninguna liquidación real —p.ej. Jaqueline Dueñas— aparecía en
    # el filtro y siempre regresaba "sin resultados"), y de paso se
    # completan los que sí tienen liquidaciones pero no están en el catálogo
    # (p.ej. Paola Huerta o Gabriela González como desarrolladoras). El
    # LEFT JOIN trae la plaza cuando el catálogo la tiene, para poder acotar
    # por Oficina; si no la tiene, ese vendedor/desarrollador queda sin
    # acotar (se ve con "Todas", pero no bajo una oficina específica).
    vendedores_catalogo_reporte = db.execute("""
        SELECT DISTINCT cld.vendedor AS vendedor, cv.plaza AS plaza
        FROM comisiones_liquidacion_detalle cld
        LEFT JOIN catalogo_vendedores cv ON cv.vendedor = cld.vendedor
        WHERE cld.vendedor IS NOT NULL AND cld.vendedor <> ''
        ORDER BY vendedor
    """).fetchall()
    desarrolladores_catalogo_reporte = db.execute("""
        SELECT DISTINCT cld.desarrollador AS desarrollador, cd.plaza AS plaza
        FROM comisiones_liquidacion_detalle cld
        LEFT JOIN catalogo_desarrolladores cd ON cd.desarrollador = cld.desarrollador
        WHERE cld.desarrollador IS NOT NULL AND cld.desarrollador <> ''
        ORDER BY desarrollador
    """).fetchall()
    # catalogo_desarrolladores.plaza casi nunca está capturada (a diferencia
    # de catalogo_vendedores, donde sí), así que para poder acotar el select
    # de Desarrollador según la Oficina elegida se deriva de los datos reales:
    # con qué vendedores (y por lo tanto qué plaza) ha aparecido cada
    # desarrollador en las liquidaciones ya cargadas.
    plaza_por_vendedor_reporte = {
        normalizar(r["vendedor"]): r["plaza"] for r in db.execute("SELECT vendedor, plaza FROM catalogo_vendedores")
    }
    desarrolladores_por_oficina = {}
    for r in db.execute(
        "SELECT DISTINCT vendedor, desarrollador FROM comisiones_liquidacion_detalle "
        "WHERE vendedor IS NOT NULL AND desarrollador IS NOT NULL"
    ):
        plaza = plaza_por_vendedor_reporte.get(normalizar(r["vendedor"]))
        if plaza:
            desarrolladores_por_oficina.setdefault(plaza, set()).add(r["desarrollador"])
    desarrolladores_por_oficina = {k: sorted(v) for k, v in desarrolladores_por_oficina.items()}
    # Gráfica: los últimos 6 folios cargados, comisión de vendedor + desarrollador.
    historial_folios = [
        {
            "folio": r["folio"], "descripcion": r["descripcion"], "bookings": r["bookings"],
            "vendedor": float(r["vendedor"]), "desarrollador": float(r["desarrollador"]), "profit": float(r["profit"]),
        }
        for r in db.execute(
            "SELECT folio, max(descripcion) AS descripcion, count(*) AS bookings, sum(total_vendedor) AS vendedor, "
            "sum(total_desarrollador) AS desarrollador, sum(profit) AS profit "
            "FROM comisiones_liquidacion_detalle WHERE folio >= 40 GROUP BY folio ORDER BY folio DESC LIMIT 6"
        ).fetchall()
    ][::-1]
    db.close()

    return render_template(
        "comisiones.html",
        historial_folios=historial_folios,
        folios_disponibles=folios_disponibles,
        folios_cargolink=folios_cargolink,
        folio_actual=folio_actual,
        descripcion=descripcion,
        filas=filas,
        filas_json=filas_json,
        total_profit=total_profit,
        total_vendedor=total_vendedor,
        total_desarrollador=total_desarrollador,
        total_venta=total_venta,
        margen_total=margen_total,
        total_liquidar=total_vendedor + total_desarrollador,
        por_vendedor=por_vendedor,
        por_desarrollador=por_desarrollador,
        cobros_cargados=cobros_cargados,
        buscar_booking=buscar_booking,
        resultados_busqueda_booking=resultados_busqueda_booking,
        anios_disponibles=anios_disponibles,
        oficinas_disponibles=oficinas_disponibles,
        vendedores_catalogo_reporte=vendedores_catalogo_reporte,
        desarrolladores_catalogo_reporte=desarrolladores_catalogo_reporte,
        desarrolladores_por_oficina_json=json.dumps(desarrolladores_por_oficina),
    )


@app.route("/comisiones/reporte-bookings")
@login_required
def comisiones_reporte_bookings():
    """JSON para la ventana emergente de "Bookings por periodo/oficina/
    vendedor" junto al buscador de booking: cruza comisiones_liquidacion_detalle
    (folio, comisión pagada) con reporte_bookings (fecha real del booking, para
    poder filtrar por año/mes de creación) y catalogo_vendedores (para el
    filtro de oficina/plaza, igual que el resto de la app)."""
    if not usuario_puede_comisiones():
        return {"error": "No tienes permiso para ver Comisiones."}, 403

    anio = request.args.get("anio", type=int)
    mes = request.args.get("mes", type=int)
    oficina_filtro = (request.args.get("oficina") or "").strip()
    vendedor_filtro = (request.args.get("vendedor") or "").strip()
    desarrollador_filtro = (request.args.get("desarrollador") or "").strip()

    db = get_db()
    plaza_por_vendedor = {
        normalizar(r["vendedor"]): r["plaza"] for r in db.execute("SELECT vendedor, plaza FROM catalogo_vendedores")
    }
    condiciones = []
    parametros = []
    if anio:
        condiciones.append("extract(year from rb.fecha) = %s")
        parametros.append(anio)
    if mes:
        condiciones.append("extract(month from rb.fecha) = %s")
        parametros.append(mes)
    if vendedor_filtro:
        condiciones.append("cld.vendedor = %s")
        parametros.append(vendedor_filtro)
    if desarrollador_filtro:
        condiciones.append("cld.desarrollador = %s")
        parametros.append(desarrollador_filtro)
    where_sql = ("WHERE " + " AND ".join(condiciones)) if condiciones else ""

    filas = db.execute(f"""
        SELECT cld.booking, cld.folio, cld.vendedor, cld.total_vendedor,
               cld.desarrollador, cld.total_desarrollador
        FROM comisiones_liquidacion_detalle cld
        LEFT JOIN reporte_bookings rb ON rb.referencia = cld.booking
        {where_sql}
        ORDER BY cld.booking
    """, parametros).fetchall()
    db.close()

    resultado = []
    for f in filas:
        plaza = plaza_por_vendedor.get(normalizar(f["vendedor"]), "#N/D")
        if oficina_filtro and plaza != oficina_filtro:
            continue
        resultado.append({
            "booking": f["booking"],
            "folio": f["folio"],
            "vendedor": f["vendedor"] or "",
            "comision_vendedor": float(f["total_vendedor"]),
            "desarrollador": f["desarrollador"] or "",
            "comision_desarrollador": float(f["total_desarrollador"]),
        })
    return {"filas": resultado}


@app.route("/comisiones/reporte-bookings/exportar")
@login_required
def comisiones_reporte_bookings_exportar():
    """Exporta a Excel el mismo resultado que arma comisiones_reporte_bookings,
    con los filtros de año/mes/oficina/vendedor/desarrollador pasados por
    query string desde la ventana emergente."""
    if not usuario_puede_comisiones():
        flash("No tienes permiso para ver Comisiones.")
        return redirect(url_for("dashboard_plazas_vendedores"))

    anio = request.args.get("anio", type=int)
    mes = request.args.get("mes", type=int)
    oficina_filtro = (request.args.get("oficina") or "").strip()
    vendedor_filtro = (request.args.get("vendedor") or "").strip()
    desarrollador_filtro = (request.args.get("desarrollador") or "").strip()

    db = get_db()
    plaza_por_vendedor = {
        normalizar(r["vendedor"]): r["plaza"] for r in db.execute("SELECT vendedor, plaza FROM catalogo_vendedores")
    }
    condiciones = []
    parametros = []
    if anio:
        condiciones.append("extract(year from rb.fecha) = %s")
        parametros.append(anio)
    if mes:
        condiciones.append("extract(month from rb.fecha) = %s")
        parametros.append(mes)
    if vendedor_filtro:
        condiciones.append("cld.vendedor = %s")
        parametros.append(vendedor_filtro)
    if desarrollador_filtro:
        condiciones.append("cld.desarrollador = %s")
        parametros.append(desarrollador_filtro)
    where_sql = ("WHERE " + " AND ".join(condiciones)) if condiciones else ""

    filas = db.execute(f"""
        SELECT cld.booking, cld.folio, cld.vendedor, cld.total_vendedor,
               cld.desarrollador, cld.total_desarrollador
        FROM comisiones_liquidacion_detalle cld
        LEFT JOIN reporte_bookings rb ON rb.referencia = cld.booking
        {where_sql}
        ORDER BY cld.booking
    """, parametros).fetchall()
    db.close()

    encabezados = ["Booking", "Folio de pago", "Vendedor", "Comisión Vendedor", "Desarrollador", "Comisión Desarrollador"]
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Bookings"
    for col, encabezado in enumerate(encabezados, start=1):
        celda = ws.cell(row=1, column=col, value=encabezado)
        celda.font = Font(bold=True, color="FFFFFF")
        celda.fill = PatternFill(fill_type="solid", fgColor="C1502E")

    fila_excel = 2
    for f in filas:
        plaza = plaza_por_vendedor.get(normalizar(f["vendedor"]), "#N/D")
        if oficina_filtro and plaza != oficina_filtro:
            continue
        ws.cell(row=fila_excel, column=1, value=f["booking"])
        ws.cell(row=fila_excel, column=2, value=f"Folio {f['folio']}")
        ws.cell(row=fila_excel, column=3, value=f["vendedor"] or "")
        celda_cv = ws.cell(row=fila_excel, column=4, value=float(f["total_vendedor"]))
        celda_cv.number_format = "#,##0.00"
        ws.cell(row=fila_excel, column=5, value=f["desarrollador"] or "")
        celda_cd = ws.cell(row=fila_excel, column=6, value=float(f["total_desarrollador"]))
        celda_cd.number_format = "#,##0.00"
        fila_excel += 1

    for col, ancho in zip("ABCDEF", [18, 14, 26, 16, 26, 18]):
        ws.column_dimensions[col].width = ancho

    buffer = io.BytesIO()
    wb.save(buffer)
    buffer.seek(0)
    return send_file(
        buffer, as_attachment=True, download_name="Bookings_por_periodo.xlsx",
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


@app.route("/comisiones/exportar")
@login_required
def comisiones_exportar():
    if not usuario_puede_comisiones():
        flash("No tienes permiso para ver Comisiones.")
        return redirect(url_for("dashboard_plazas_vendedores"))

    folio = request.args.get("folio", type=int)
    campo = request.args.get("campo")
    nombre = request.args.get("nombre", "")
    if folio is None or campo not in ("vendedor", "desarrollador") or not nombre:
        flash("Parámetros inválidos para exportar.")
        return redirect(url_for("comisiones"))

    db = get_db()
    filas = db.execute(
        f"SELECT * FROM comisiones_liquidacion_detalle WHERE folio = %s AND {campo} = %s ORDER BY booking",
        (folio, nombre),
    ).fetchall()
    descripcion = filas[0]["descripcion"] if filas else ""

    venta_por_booking = {}
    if filas:
        bookings = [f["booking"] for f in filas]
        for r in db.execute("SELECT referencia, venta FROM reporte_bookings WHERE referencia = ANY(%s)", (bookings,)):
            venta_por_booking[r["referencia"]] = float(r["venta"])
    db.close()

    campo_total = "total_vendedor" if campo == "vendedor" else "total_desarrollador"
    etiqueta = "Vendedor" if campo == "vendedor" else "Desarrollador"

    profit_total = sum(float(f["profit"]) for f in filas)
    comision_total = sum(float(f[campo_total]) for f in filas)
    venta_total = sum(venta_por_booking.get(f["booking"], 0.0) for f in filas)
    margen = (profit_total / venta_total) if venta_total else 0.0

    amarillo = PatternFill(fill_type="solid", fgColor="FFF59D")
    naranja = PatternFill(fill_type="solid", fgColor="C1502E")
    lado = Side(style="thin", color="E6C200")
    borde = Border(left=lado, right=lado, top=lado, bottom=lado)
    centrado = Alignment(horizontal="center", vertical="center")
    izquierda = Alignment(horizontal="left", vertical="center")
    derecha = Alignment(horizontal="right", vertical="center")

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Comisiones"

    ws.merge_cells("A1:C1")
    titulo = ws["A1"]
    titulo.value = f"Comisiones {descripcion}"
    titulo.font = Font(bold=True, size=13)
    titulo.alignment = centrado
    ws.row_dimensions[1].height = 22

    ws["A3"] = etiqueta
    ws["A3"].font = Font(bold=True)
    ws.merge_cells("B3:C3")
    ws["B3"] = nombre
    ws["B3"].font = Font(bold=True)
    ws["B3"].alignment = centrado
    for coord in ("A3", "B3", "C3"):
        ws[coord].fill = amarillo
        ws[coord].border = borde

    stats = [
        ("Cantidad de Booking", len(filas), None),
        ("Venta Total USD", venta_total, "#,##0.00"),
        ("Profit USD", profit_total, "#,##0.00"),
        ("Margen", margen, "0.00%"),
        ("Comisión", comision_total, "#,##0.00"),
    ]
    fila = 5
    for etq, valor, formato in stats:
        celda_etq = ws.cell(row=fila, column=1, value=etq)
        celda_etq.font = Font(bold=True)
        celda_etq.fill = amarillo
        celda_etq.border = borde
        celda_valor = ws.cell(row=fila, column=2, value=valor)
        celda_valor.font = Font(bold=True)
        celda_valor.alignment = derecha
        celda_valor.fill = amarillo
        celda_valor.border = borde
        if formato:
            celda_valor.number_format = formato
        fila += 1

    fila_tabla = fila + 1
    encabezados = ["Booking", "Profit", f"Comisión {etiqueta}"]
    for col, encabezado in enumerate(encabezados, start=1):
        celda = ws.cell(row=fila_tabla, column=col, value=encabezado)
        celda.fill = naranja
        celda.font = Font(bold=True, color="FFFFFF")
        celda.alignment = centrado if col == 1 else derecha

    for i, f in enumerate(filas, start=fila_tabla + 1):
        ws.cell(row=i, column=1, value=f["booking"]).alignment = izquierda
        celda_profit = ws.cell(row=i, column=2, value=float(f["profit"]))
        celda_profit.number_format = "#,##0.00"
        celda_profit.alignment = derecha
        celda_com = ws.cell(row=i, column=3, value=float(f[campo_total]))
        celda_com.number_format = "#,##0.00"
        celda_com.alignment = derecha

    ws.column_dimensions["A"].width = 20
    ws.column_dimensions["B"].width = 16
    ws.column_dimensions["C"].width = 20
    ws.freeze_panes = ws.cell(row=fila_tabla + 1, column=1).coordinate

    buffer = io.BytesIO()
    wb.save(buffer)
    buffer.seek(0)
    nombre_archivo = re.sub(r"[^a-zA-Z0-9]+", "_", f"Comisiones_{nombre}_{descripcion}").strip("_") + ".xlsx"
    return send_file(
        buffer, as_attachment=True, download_name=nombre_archivo,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


@app.route("/comisiones/cargar", methods=["POST"])
@admin_required
def comisiones_cargar():
    folio_raw = (request.form.get("folio") or "").strip()
    try:
        folio = int(folio_raw)
    except ValueError:
        flash("Folio inválido.")
        return redirect(url_for("comisiones"))

    try:
        resultado = descargar_liquidacion_vendedor_cargolink(folio)
    except RuntimeError as e:
        flash(str(e))
        return redirect(url_for("comisiones"))

    db = get_db()
    # Se borra lo que ya no viene en el detalle fresco de CargoLink (p. ej.
    # un booking que se cayó de la liquidación), pero la inserción es un
    # upsert sobre (folio, booking, folio_cobro) en vez de un INSERT plano:
    # si dos solicitudes de "Cargar folio" para el mismo folio corren
    # traslapadas (un doble clic mientras se espera la respuesta lenta de
    # CargoLink), la segunda actualiza las filas de la primera en vez de
    # duplicarlas — antes las dos alcanzaban a borrar antes de que ninguna
    # insertara, y terminaban insertando el detalle completo dos veces
    # (le pasó al folio 60: 422 bookings duplicados, 844 filas).
    db.execute("DELETE FROM comisiones_liquidacion_detalle WHERE folio = %s", (folio,))
    for d in resultado["detalle"]:
        db.execute(
            """
            INSERT INTO comisiones_liquidacion_detalle
                (folio, descripcion, booking, folio_cobro, profit, vendedor, pct_vendedor,
                 total_vendedor, desarrollador, pct_desarrollador, total_desarrollador)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (folio, booking, folio_cobro) DO UPDATE SET
                descripcion = EXCLUDED.descripcion,
                profit = EXCLUDED.profit,
                vendedor = EXCLUDED.vendedor,
                pct_vendedor = EXCLUDED.pct_vendedor,
                total_vendedor = EXCLUDED.total_vendedor,
                desarrollador = EXCLUDED.desarrollador,
                pct_desarrollador = EXCLUDED.pct_desarrollador,
                total_desarrollador = EXCLUDED.total_desarrollador,
                cargado_en = now()
            """,
            (
                resultado["folio"], resultado["descripcion"], d["booking"], d["folio_cobro"], d["profit"],
                d["vendedor"], d["pct_vendedor"], d["total_vendedor"], d["desarrollador"],
                d["pct_desarrollador"], d["total_desarrollador"],
            ),
        )
    db.commit()
    db.close()

    flash(f"Folio {folio} cargado: {len(resultado['detalle'])} booking(s).")
    return redirect(url_for("comisiones", folio=folio))


@app.route("/comisiones/cobros/cargar", methods=["POST"])
@admin_required
def comisiones_cobros_cargar():
    folio_raw = (request.form.get("folio") or "").strip()
    descripcion = (request.form.get("descripcion") or "").strip()
    fecha_ini = (request.form.get("fecha_ini") or "").strip()
    fecha_fin = (request.form.get("fecha_fin") or "").strip()
    try:
        folio = int(folio_raw)
    except ValueError:
        flash("Folio inválido.")
        return redirect(url_for("comisiones"))
    if not DATE_RE.match(fecha_ini) or not DATE_RE.match(fecha_fin):
        flash("Selecciona una fecha inicial y una fecha final válidas.")
        return redirect(url_for("comisiones", folio=folio))

    etiqueta = f"{folio} {descripcion}".strip()

    try:
        cobros = descargar_concentrado_cobros_cargolink(fecha_ini, fecha_fin)
    except RuntimeError as e:
        flash(str(e))
        return redirect(url_for("comisiones", folio=folio))

    db = get_db()
    db.execute("DELETE FROM comisiones_cobros_detalle WHERE folio = %s", (folio,))
    for c in cobros:
        db.execute(
            """
            INSERT INTO comisiones_cobros_detalle
                (folio, etiqueta, folio_cobro, folio_factura, referencia, uuid, tipo_docto, tipo_referencia,
                 cliente, fecha_factura, fecha_cobro, dias_diferencia, fecha_timbre, banco, moneda,
                 subtotal, iva, descuento, retencion, total)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                folio, etiqueta, c["folio_cobro"], c["folio_factura"], c["referencia"], c["uuid"],
                c["tipo_docto"], c["tipo_referencia"], c["cliente"], c["fecha_factura"], c["fecha_cobro"],
                c["dias_diferencia"], c["fecha_timbre"], c["banco"], c["moneda"], c["subtotal"], c["iva"],
                c["descuento"], c["retencion"], c["total"],
            ),
        )
    db.commit()
    db.close()

    flash(f'Cobros cargados para "{etiqueta}": {len(cobros)} registro(s).')
    return redirect(url_for("comisiones", folio=folio))


def calcular_comisiones_acotadas(
    filas, cobros_por_booking, tasa_usd, tasa_eur, dias_umbral,
    pct_vendedor_arriba, pct_vendedor_debajo, pct_desarrollador_arriba, pct_desarrollador_debajo,
    cliente_por_booking,
):
    """Modo 'Por días': por cada booking se reparte el profit entre sus
    cobros según su % de participación en MXN (convirtiendo USD/EUR con la
    tasa dada), agrupando ese % en dos buckets según dias_diferencia
    (> dias_umbral o <= dias_umbral). A cada bucket se le aplica una tasa
    distinta para vendedor y desarrollador, y la comisión es la suma de
    ambos. Se aplica a TODOS los bookings del folio (sin filtro de
    cliente). Si el booking no tiene cobros utilizables (sin registros,
    sin dias_diferencia, o en una moneda sin tasa) se mantiene su
    comisión actual sin cambios."""
    tasas_moneda = {"MXN": 1.0, "USD": tasa_usd, "EUR": tasa_eur}
    resultado = []
    for f in filas:
        booking = f["booking"]
        profit = float(f["profit"])
        total_vendedor_actual = float(f["total_vendedor"])
        total_desarrollador_actual = float(f["total_desarrollador"])
        cliente = cliente_por_booking.get(booking)

        cobros_raw = cobros_por_booking.get(booking) or []
        filas_calc = []
        for c in cobros_raw:
            tasa = tasas_moneda.get(c["moneda"])
            usable = tasa is not None and c["dias_diferencia"] is not None
            monto_mxn = float(c["total"]) * tasa if tasa is not None else None
            filas_calc.append({"c": c, "monto_mxn": monto_mxn, "dias": c["dias_diferencia"], "usable": usable})

        usables = [v for v in filas_calc if v["usable"]]
        suma_mxn = sum(v["monto_mxn"] for v in usables)
        con_regla = bool(usables) and suma_mxn != 0
        motivo_sin_regla = None if con_regla else "cobros"

        if con_regla:
            for v in usables:
                v["pct"] = v["monto_mxn"] / suma_mxn * 100
            pct_arriba = sum(v["pct"] for v in usables if v["dias"] > dias_umbral)
            pct_debajo = sum(v["pct"] for v in usables if v["dias"] <= dias_umbral)
            profit_arriba = profit * pct_arriba / 100
            profit_debajo = profit * pct_debajo / 100
            total_vendedor_acotada = round(
                profit_arriba * pct_vendedor_arriba / 100 + profit_debajo * pct_vendedor_debajo / 100, 2
            )
            total_desarrollador_acotada = round(
                profit_arriba * pct_desarrollador_arriba / 100 + profit_debajo * pct_desarrollador_debajo / 100, 2
            )
        else:
            pct_arriba = pct_debajo = None
            total_vendedor_acotada = total_vendedor_actual
            total_desarrollador_acotada = total_desarrollador_actual

        cobros_out = []
        for v in filas_calc:
            c = v["c"]
            bucket = None
            if v["usable"]:
                bucket = "arriba" if v["dias"] > dias_umbral else "debajo"
            cobros_out.append({
                "folio_cobro": c["folio_cobro"],
                "folio_factura": c["folio_factura"],
                "uuid": c["uuid"],
                "tipo_docto": c["tipo_docto"],
                "tipo_referencia": c["tipo_referencia"],
                "cliente": c["cliente"],
                "fecha_factura": c["fecha_factura"].strftime("%Y-%m-%d") if c["fecha_factura"] else None,
                "fecha_cobro": c["fecha_cobro"].strftime("%Y-%m-%d") if c["fecha_cobro"] else None,
                "dias_diferencia": c["dias_diferencia"],
                "fecha_timbre": c["fecha_timbre"],
                "banco": c["banco"],
                "moneda": c["moneda"],
                "subtotal": float(c["subtotal"]),
                "iva": float(c["iva"]),
                "descuento": float(c["descuento"]),
                "retencion": float(c["retencion"]),
                "total": float(c["total"]),
                "monto_mxn": round(v["monto_mxn"], 2) if v["monto_mxn"] is not None else None,
                "pct_participacion": round(v["pct"], 2) if v.get("pct") is not None else None,
                "bucket": bucket,
            })

        resultado.append({
            "booking": booking, "vendedor": f["vendedor"], "desarrollador": f["desarrollador"],
            "cliente": cliente,
            "profit": profit,
            "pct_arriba": round(pct_arriba, 2) if pct_arriba is not None else None,
            "pct_debajo": round(pct_debajo, 2) if pct_debajo is not None else None,
            "pct_vendedor_aplicado": None,
            "pct_desarrollador_aplicado": None,
            "total_vendedor_actual": total_vendedor_actual, "total_vendedor_acotada": total_vendedor_acotada,
            "total_desarrollador_actual": total_desarrollador_actual,
            "total_desarrollador_acotada": total_desarrollador_acotada,
            "con_regla": con_regla,
            "motivo_sin_regla": motivo_sin_regla,
            "cobros": cobros_out,
        })
    return resultado


def calcular_comisiones_por_cliente(filas, cobros_por_booking, cliente_por_booking, tasas_por_cliente):
    """Modo 'Por cliente': para cada cliente marcado se captura un % fijo
    de comisión de vendedor y de desarrollador (tasas_por_cliente:
    {cliente: (pct_vendedor, pct_desarrollador)}), aplicado directo sobre
    el profit del booking — sin días ni buckets. Los bookings cuyo
    cliente no está en tasas_por_cliente mantienen su comisión actual
    sin cambios."""
    resultado = []
    for f in filas:
        booking = f["booking"]
        profit = float(f["profit"])
        total_vendedor_actual = float(f["total_vendedor"])
        total_desarrollador_actual = float(f["total_desarrollador"])
        cliente = cliente_por_booking.get(booking)
        tasas = tasas_por_cliente.get(cliente)
        con_regla = tasas is not None
        pct_vendedor_aplicado = pct_desarrollador_aplicado = None

        if con_regla:
            pct_vendedor_aplicado, pct_desarrollador_aplicado = tasas
            total_vendedor_acotada = round(profit * pct_vendedor_aplicado / 100, 2)
            total_desarrollador_acotada = round(profit * pct_desarrollador_aplicado / 100, 2)
        else:
            total_vendedor_acotada = total_vendedor_actual
            total_desarrollador_acotada = total_desarrollador_actual

        cobros_out = []
        for c in cobros_por_booking.get(booking) or []:
            cobros_out.append({
                "folio_cobro": c["folio_cobro"],
                "folio_factura": c["folio_factura"],
                "uuid": c["uuid"],
                "tipo_docto": c["tipo_docto"],
                "tipo_referencia": c["tipo_referencia"],
                "cliente": c["cliente"],
                "fecha_factura": c["fecha_factura"].strftime("%Y-%m-%d") if c["fecha_factura"] else None,
                "fecha_cobro": c["fecha_cobro"].strftime("%Y-%m-%d") if c["fecha_cobro"] else None,
                "dias_diferencia": c["dias_diferencia"],
                "fecha_timbre": c["fecha_timbre"],
                "banco": c["banco"],
                "moneda": c["moneda"],
                "subtotal": float(c["subtotal"]),
                "iva": float(c["iva"]),
                "descuento": float(c["descuento"]),
                "retencion": float(c["retencion"]),
                "total": float(c["total"]),
                "monto_mxn": None,
                "pct_participacion": None,
                "bucket": None,
            })

        resultado.append({
            "booking": booking, "vendedor": f["vendedor"], "desarrollador": f["desarrollador"],
            "cliente": cliente,
            "profit": profit,
            "pct_arriba": None, "pct_debajo": None,
            "pct_vendedor_aplicado": pct_vendedor_aplicado,
            "pct_desarrollador_aplicado": pct_desarrollador_aplicado,
            "total_vendedor_actual": total_vendedor_actual, "total_vendedor_acotada": total_vendedor_acotada,
            "total_desarrollador_actual": total_desarrollador_actual,
            "total_desarrollador_acotada": total_desarrollador_acotada,
            "con_regla": con_regla,
            "motivo_sin_regla": None if con_regla else "cliente",
            "cobros": cobros_out,
        })
    return resultado


@app.route("/comisiones-acotadas")
@login_required
def comisiones_acotadas():
    if not permisos_frescos_usuario().get("es_admin"):
        flash("No tienes permiso para ver Comisiones Acotadas.")
        return redirect(url_for("dashboard_plazas_vendedores"))

    db = get_db()
    folios_disponibles = db.execute(
        "SELECT DISTINCT folio, descripcion FROM comisiones_liquidacion_detalle WHERE folio >= 40 ORDER BY folio DESC"
    ).fetchall()

    folio_solicitado = request.args.get("folio", type=int)
    folio_actual = folio_solicitado or (folios_disponibles[0]["folio"] if folios_disponibles else None)

    tasa_usd = request.args.get("usd", type=float)
    tasa_eur = request.args.get("eur", type=float)
    dias_umbral = request.args.get("dias", type=int) or 35
    pct_vendedor_arriba = request.args.get("pct_v_arriba", type=float)
    pct_vendedor_arriba = 5.0 if pct_vendedor_arriba is None else pct_vendedor_arriba
    pct_desarrollador_arriba = request.args.get("pct_d_arriba", type=float)
    pct_desarrollador_arriba = 1.0 if pct_desarrollador_arriba is None else pct_desarrollador_arriba
    pct_vendedor_debajo = 7.0
    pct_desarrollador_debajo = 2.0
    modo = request.args.get("modo") or "dias"
    if modo not in ("dias", "cliente"):
        modo = "dias"
    clientes_seleccionados = [c for c in request.args.getlist("cliente") if c]

    filas = []
    descripcion = None
    resultados = []
    clientes_disponibles = []
    tasas_por_cliente = {}
    if folio_actual is not None:
        filas = db.execute(
            "SELECT * FROM comisiones_liquidacion_detalle WHERE folio = %s ORDER BY booking", (folio_actual,)
        ).fetchall()
        if filas:
            descripcion = filas[0]["descripcion"]
            bookings = [f["booking"] for f in filas]
            cobros_por_booking = {}
            for r in db.execute(
                "SELECT referencia, folio_cobro, folio_factura, uuid, tipo_docto, tipo_referencia, cliente, "
                "fecha_factura, fecha_cobro, dias_diferencia, fecha_timbre, banco, moneda, subtotal, iva, "
                "descuento, retencion, total "
                "FROM comisiones_cobros_detalle WHERE referencia = ANY(%s) ORDER BY fecha_cobro",
                (bookings,),
            ):
                cobros_por_booking.setdefault(r["referencia"], []).append(r)

            cliente_por_booking = {}
            for r in db.execute(
                "SELECT referencia, cliente_servicio FROM reporte_bookings WHERE referencia = ANY(%s)",
                (bookings,),
            ):
                cliente_por_booking[r["referencia"]] = r["cliente_servicio"]
            clientes_disponibles = sorted({c for c in cliente_por_booking.values() if c})

            for c in clientes_seleccionados:
                pct_v = request.args.get(f"pct_v__{c}", type=float)
                pct_d = request.args.get(f"pct_d__{c}", type=float)
                if pct_v is not None and pct_d is not None:
                    tasas_por_cliente[c] = (pct_v, pct_d)

            if modo == "dias" and tasa_usd and tasa_eur:
                resultados = calcular_comisiones_acotadas(
                    filas, cobros_por_booking, tasa_usd, tasa_eur, dias_umbral,
                    pct_vendedor_arriba, pct_vendedor_debajo, pct_desarrollador_arriba, pct_desarrollador_debajo,
                    cliente_por_booking,
                )
            elif modo == "cliente" and tasas_por_cliente:
                resultados = calcular_comisiones_por_cliente(
                    filas, cobros_por_booking, cliente_por_booking, tasas_por_cliente
                )
    db.close()

    con_regla = sum(1 for r in resultados if r["con_regla"])
    sin_regla_cliente = sum(1 for r in resultados if r["motivo_sin_regla"] == "cliente")
    sin_regla_cobros = sum(1 for r in resultados if r["motivo_sin_regla"] == "cobros")
    total_vendedor_actual = sum(r["total_vendedor_actual"] for r in resultados)
    total_vendedor_acotada = sum(r["total_vendedor_acotada"] for r in resultados)
    total_desarrollador_actual = sum(r["total_desarrollador_actual"] for r in resultados)
    total_desarrollador_acotada = sum(r["total_desarrollador_acotada"] for r in resultados)

    def agrupar(campo_nombre, campo_actual, campo_acotada):
        grupos = {}
        for r in resultados:
            nombre = r[campo_nombre] or "(sin nombre)"
            g = grupos.setdefault(nombre, {"nombre": nombre, "cant_book": 0, "actual": 0.0, "acotada": 0.0})
            g["cant_book"] += 1
            g["actual"] += r[campo_actual]
            g["acotada"] += r[campo_acotada]
        return sorted(grupos.values(), key=lambda g: g["acotada"], reverse=True)

    por_vendedor = agrupar("vendedor", "total_vendedor_actual", "total_vendedor_acotada")
    por_desarrollador = agrupar("desarrollador", "total_desarrollador_actual", "total_desarrollador_acotada")

    resultados_json = json.dumps(resultados).replace("</", "<\\/")

    return render_template(
        "comisiones_acotadas.html",
        folios_disponibles=folios_disponibles,
        folio_actual=folio_actual,
        descripcion=descripcion,
        tasa_usd=tasa_usd,
        tasa_eur=tasa_eur,
        dias_umbral=dias_umbral,
        pct_vendedor_arriba=pct_vendedor_arriba,
        pct_vendedor_debajo=pct_vendedor_debajo,
        pct_desarrollador_arriba=pct_desarrollador_arriba,
        pct_desarrollador_debajo=pct_desarrollador_debajo,
        modo=modo,
        clientes_disponibles=clientes_disponibles,
        clientes_seleccionados=clientes_seleccionados,
        tasas_por_cliente=tasas_por_cliente,
        resultados=resultados,
        resultados_json=resultados_json,
        total_bookings=len(filas),
        con_regla=con_regla,
        sin_regla_cliente=sin_regla_cliente,
        sin_regla_cobros=sin_regla_cobros,
        total_vendedor_actual=total_vendedor_actual,
        total_vendedor_acotada=total_vendedor_acotada,
        total_desarrollador_actual=total_desarrollador_actual,
        total_desarrollador_acotada=total_desarrollador_acotada,
        por_vendedor=por_vendedor,
        por_desarrollador=por_desarrollador,
    )


@app.route("/administracion/antiguedad-saldos")
@login_required
def administracion_antiguedad_saldos():
    if not usuario_puede_ver_administracion():
        flash("No tienes permiso para ver Administración.")
        return redirect(url_for("dashboard_plazas_vendedores"))

    reporte = None
    error = None
    try:
        reporte = descargar_antiguedad_saldos_cargolink()
    except RuntimeError as e:
        error = str(e)

    filas_json = json.dumps(reporte["facturas"]).replace("</", "<\\/") if reporte else "[]"
    facturas_vencidas = sum(
        1 for f in (reporte["facturas"] if reporte else [])
        if f["dias_vencimiento"] is not None and f["dias_vencimiento"] < 0
    )
    buckets = [(b, ANTIGUEDAD_BUCKET_LABELS[b]) for b in reporte["buckets"]] if reporte else []

    clientes_unicos = []
    clientes_agrupados = []
    monedas_disponibles = []
    envio_activo = set()
    if reporte:
        vistos = set()
        for f in reporte["filas"]:
            if f["id_cliente"] and f["id_cliente"] not in vistos:
                vistos.add(f["id_cliente"])
                clientes_unicos.append({"id_cliente": f["id_cliente"], "cliente": f["cliente"]})
        clientes_unicos.sort(key=lambda c: c["cliente"])

        # Vista "Agrupada por cliente": un cliente puede tener saldo en varias
        # monedas (reporte.filas trae un renglón por cliente+moneda); aquí se
        # agrupan esos renglones bajo su cliente para que, al expandirlo, se
        # vea el desglose por moneda (cada moneda sigue siendo su propio
        # renglón — nunca se suman montos de monedas distintas entre sí).
        por_cliente = {}
        orden_clientes = []
        for f in reporte["filas"]:
            clave = f["id_cliente"] or f["cliente"]
            if clave not in por_cliente:
                por_cliente[clave] = {"id_cliente": f["id_cliente"], "cliente": f["cliente"], "filas": []}
                orden_clientes.append(clave)
            por_cliente[clave]["filas"].append(f)
        for clave in orden_clientes:
            clientes_agrupados.append(por_cliente[clave])
        clientes_agrupados.sort(key=lambda g: g["cliente"])

        monedas_disponibles = sorted(reporte["totales_moneda"].keys())

        db = get_db()
        envio_activo = {
            r["id_cliente"]
            for r in db.execute("SELECT id_cliente FROM antiguedad_saldos_envio_clientes WHERE activo").fetchall()
        }
        db.close()

    contactos_por_id = obtener_contactos_por_cliente()

    db = get_db()
    copia_correos = db.execute("SELECT id, correo FROM antiguedad_saldos_copia_correos ORDER BY creado_en").fetchall()
    db.close()

    return render_template(
        "administracion_antiguedad_saldos.html",
        reporte=reporte,
        error=error,
        facturas_json=filas_json,
        buckets=buckets,
        facturas_vencidas=facturas_vencidas,
        clientes_unicos=clientes_unicos,
        clientes_agrupados=clientes_agrupados,
        monedas_disponibles=monedas_disponibles,
        envio_activo=envio_activo,
        contactos_por_id=contactos_por_id,
        copia_correos=copia_correos,
        contacto_cobranza=contacto_estado_cuenta(),
    )


@app.route("/administracion/estado-cuenta/contacto", methods=["POST"])
@login_required
def administracion_estado_cuenta_contacto():
    """Datos de contacto (cobranza) que se imprimen al pie del estado de cuenta."""
    if not usuario_puede_ver_administracion():
        flash("No tienes permiso para ver Administración.")
        return redirect(url_for("dashboard_plazas_vendedores"))
    campos = {k: (request.form.get(k) or "").strip()[:120] or None for k in ("nombre", "puesto", "telefono", "correo")}
    db = get_db()
    db.execute("""
        INSERT INTO estado_cuenta_contacto (id, nombre, puesto, telefono, correo) VALUES (1, %(nombre)s, %(puesto)s, %(telefono)s, %(correo)s)
        ON CONFLICT (id) DO UPDATE SET nombre = EXCLUDED.nombre, puesto = EXCLUDED.puesto, telefono = EXCLUDED.telefono,
            correo = EXCLUDED.correo, actualizado_en = now()
    """, campos)
    db.commit()
    db.close()
    flash("Datos de contacto del estado de cuenta guardados.")
    return redirect(url_for("administracion_antiguedad_saldos"))


@app.route("/administracion/antiguedad-saldos/envio-semanal/guardar", methods=["POST"])
@login_required
def administracion_antiguedad_saldos_guardar_envio():
    if not usuario_puede_ver_administracion():
        flash("No tienes permiso para ver Administración.")
        return redirect(url_for("dashboard_plazas_vendedores"))

    seleccionados = set(request.form.getlist("cliente_envio"))

    try:
        reporte = descargar_antiguedad_saldos_cargolink()
    except RuntimeError as e:
        flash(f"No se pudo guardar la selección: {e}")
        return redirect(url_for("administracion_antiguedad_saldos"))

    nombre_por_id = {}
    for f in reporte["filas"]:
        if f["id_cliente"]:
            nombre_por_id[f["id_cliente"]] = f["cliente"]

    db = get_db()
    db.execute("DELETE FROM antiguedad_saldos_envio_clientes")
    guardados = 0
    for id_cliente in seleccionados:
        cliente = nombre_por_id.get(id_cliente)
        if not cliente:
            continue
        db.execute(
            "INSERT INTO antiguedad_saldos_envio_clientes (id_cliente, cliente, activo) VALUES (%s, %s, true)",
            (id_cliente, cliente),
        )
        guardados += 1
    db.commit()
    db.close()

    flash(f"Selección guardada: {guardados} cliente(s) recibirán el correo semanal de antigüedad de saldos.")
    return redirect(url_for("administracion_antiguedad_saldos"))


def obtener_copia_correos_antiguedad_saldos():
    db = get_db()
    filas = db.execute("SELECT correo FROM antiguedad_saldos_copia_correos").fetchall()
    db.close()
    return [f["correo"] for f in filas]


@app.route("/administracion/antiguedad-saldos/copia/agregar", methods=["POST"])
@login_required
def administracion_antiguedad_saldos_copia_agregar():
    if not usuario_puede_ver_administracion():
        flash("No tienes permiso para ver Administración.")
        return redirect(url_for("dashboard_plazas_vendedores"))

    correo = request.form.get("correo", "").strip().lower()
    if not correo or "@" not in correo or " " in correo:
        flash("Captura un correo válido para agregarlo en copia.")
        return redirect(url_for("administracion_antiguedad_saldos"))

    db = get_db()
    try:
        db.execute("INSERT INTO antiguedad_saldos_copia_correos (correo) VALUES (%s)", (correo,))
        db.commit()
        flash(f"{correo} se agregó en copia a los correos de Antigüedad de Saldos.")
    except psycopg.errors.UniqueViolation:
        db.rollback()
        flash(f"{correo} ya estaba en la lista de copia.")
    db.close()
    return redirect(url_for("administracion_antiguedad_saldos"))


@app.route("/administracion/antiguedad-saldos/copia/<int:copia_id>/eliminar", methods=["POST"])
@login_required
def administracion_antiguedad_saldos_copia_eliminar(copia_id):
    if not usuario_puede_ver_administracion():
        flash("No tienes permiso para ver Administración.")
        return redirect(url_for("dashboard_plazas_vendedores"))

    db = get_db()
    db.execute("DELETE FROM antiguedad_saldos_copia_correos WHERE id = %s", (copia_id,))
    db.commit()
    db.close()
    flash("Correo quitado de la copia.")
    return redirect(url_for("administracion_antiguedad_saldos"))


RX_CONTENEDOR = re.compile(r"[A-Z]{4}\d{7}")


def contacto_estado_cuenta():
    db = get_db()
    fila = db.execute("SELECT nombre, puesto, telefono, correo FROM estado_cuenta_contacto WHERE id = 1").fetchone()
    db.close()
    return dict(fila) if fila else {}


def datos_bookings_estado_cuenta(bookings, presupuesto_segundos=5):
    """{no_booking: {"referencia", "contenedores"}}: primero lo ya guardado
    (estado_cuenta_bookings) y Operaciones marítimas; lo que falte se consulta
    en CargoLink (consultaBooking) en paralelo, con un tope de tiempo para no
    trabar la página; lo encontrado se guarda para la siguiente vez."""
    inicio = time.time()
    bookings = sorted({b for b in bookings if b})
    if not bookings:
        return {}
    db = get_db()
    datos = {r["no_booking"]: {"referencia": r["referencia"], "contenedores": r["contenedores"], "atd": r["atd"], "eta": r["eta"]}
             for r in db.execute("SELECT no_booking, referencia, contenedores, atd, eta FROM estado_cuenta_bookings WHERE no_booking = ANY(%s) AND completo", (bookings,))}
    for r in db.execute("""SELECT no_booking, datos->>'referencia' AS referencia, coalesce(datos->>'noContenedores', contenedores) AS contenedores,
                                  coalesce(nullif(datos->>'fecha_atd', ''), etd_atd::text) AS atd, coalesce(nullif(datos->>'buque_eta', ''), eta::text) AS eta
                           FROM operaciones_maritima WHERE no_booking = ANY(%s)""", ([b for b in bookings if b not in datos],)):
        datos[r["no_booking"]] = {"referencia": r["referencia"], "contenedores": r["contenedores"], "atd": r["atd"], "eta": r["eta"]}
    db.close()
    faltan = [b for b in bookings if b not in datos]
    nuevos = {}
    if faltan:
        try:
            h = {"User-Agent": "Mozilla/5.0"}
            sesion = requests.Session()
            sesion.post(CARGOLINK_LOGIN_URL, data={"usuario": os.environ.get("CARGOLINK_USUARIO", ""), "password": os.environ.get("CARGOLINK_PASSWORD", "")}, headers=h, timeout=8)
            pagina = sesion.get("https://fwd.cargolink.mx/templates/antiguedadSaldoIngreso/?m=63", headers=h, timeout=8).text
            token = re.search(r"token=([a-f0-9]{32}\d*)", pagina).group(1)

            def uno(no_booking):
                r = sesion.post(f"https://fwd.cargolink.mx/ws/cliente_conexion.php?token={token}&cat=api&fn=consultaBooking&tabla=&limit=0",
                                json={"tipo_fecha": "", "pagadoBooking": "", "no_booking": no_booking}, headers={"Content-Type": "application/json"}, timeout=10)
                v = ((r.json() or {}).get("valores") or [None])[0] or {}
                return no_booking, {"referencia": v.get("referencia"), "contenedores": v.get("no_contenedores") or v.get("contenedores"),
                                    "atd": v.get("fecha_atd"), "eta": v.get("buque_eta")}

            import concurrent.futures
            # Sin "with": al llegar al tope de tiempo no se espera a las consultas
            # pendientes (lo que falte se completa la próxima vez).
            pool = concurrent.futures.ThreadPoolExecutor(max_workers=8)
            futuros = [pool.submit(uno, b) for b in faltan]
            try:
                for fut in concurrent.futures.as_completed(futuros, timeout=max(1, presupuesto_segundos - (time.time() - inicio))):
                    try:
                        b, d = fut.result()
                        nuevos[b] = d
                    except Exception:
                        pass
            except concurrent.futures.TimeoutError:
                pass
            finally:
                pool.shutdown(wait=False, cancel_futures=True)
        except Exception:
            app.logger.exception("No se pudo consultar referencia/contenedores en CargoLink")
    if nuevos:
        datos.update(nuevos)
        try:
            db = get_db()
            db.cursor().executemany("""INSERT INTO estado_cuenta_bookings (no_booking, referencia, contenedores, atd, eta, completo) VALUES (%s, %s, %s, %s, %s, true)
                              ON CONFLICT (no_booking) DO UPDATE SET referencia = EXCLUDED.referencia, contenedores = EXCLUDED.contenedores,
                                  atd = EXCLUDED.atd, eta = EXCLUDED.eta, completo = true, actualizado_en = now()""",
                           [(b, d["referencia"], d["contenedores"], d["atd"], d["eta"]) for b, d in nuevos.items()])
            db.commit()
            db.close()
        except Exception:
            app.logger.exception("No se pudo guardar referencia/contenedores")
    def fecha_corta(x):
        x = (x or "")[:10]
        return f"{x[8:10]}-{x[5:7]}-{x[:4]}" if re.match(r"\d{4}-\d{2}-\d{2}$", x) and not x.startswith("0000") else ""
    for d in datos.values():
        d["contenedores"] = ", ".join(RX_CONTENEDOR.findall((d.get("contenedores") or "").upper()))
        d["referencia"] = (d.get("referencia") or "").strip()
        d["atd"], d["eta"] = fecha_corta(d.get("atd")), fecha_corta(d.get("eta"))
    return datos


def armar_estado_cuenta(cliente, facturas):
    """Datos del estado de cuenta de un cliente (todas sus divisas): facturas
    vencidas y por vencer con referencia, contenedor, días de crédito y días
    transcurridos, y saldos vencido / por vencer / total por divisa."""
    hoy = datetime.now(TZ_LOCAL).date()
    extra = datos_bookings_estado_cuenta([f["booking"] for f in facturas])
    filas = []
    for f in facturas:
        try:
            emision = datetime.strptime(f["fecha_factura"], "%d-%m-%Y").date()
        except (TypeError, ValueError):
            emision = None
        try:
            venc = datetime.strptime(f["vencimiento"], "%d-%m-%Y").date()
        except (TypeError, ValueError):
            venc = None
        dias_venc = f.get("dias_vencimiento")
        vencida = dias_venc is not None and dias_venc < 0
        credito = f.get("dias_credito")
        if not credito and emision and venc:
            credito = (venc - emision).days
        e = extra.get(f["booking"]) or {}
        # Contenedor como en el formato de CargoLink: "cantidad/números" si hay
        # números de contenedor, si no "cantidad/tipo" (2/40 HC, 1/PALLETS).
        numeros = [c for c in (e.get("contenedores") or "").split(", ") if c]
        carga = f.get("carga") or {}
        if numeros:
            contenedor = f"{len(numeros)}/{', '.join(numeros)}"  # con espacio para que el PDF lo parta en renglones
        elif carga:
            contenedor = ", ".join(f"{int(float(n or 0))}/{tipo}" for tipo, n in carga.items())
        else:
            contenedor = ""
        # Días transcurridos = el dato de CargoLink: negativo = días vencida, positivo = días para vencer.
        filas.append({**f, "referencia": e.get("referencia") or "", "contenedor": contenedor,
                      "atd": e.get("atd") or "", "eta": e.get("eta") or "",
                      "dias_credito": credito or 0, "dias_transcurridos": round(dias_venc) if dias_venc is not None else None,
                      "vencida": vencida, "dias_vencido": abs(round(dias_venc)) if vencida else 0})
    orden = lambda f: (f["dias_transcurridos"] if f["dias_transcurridos"] is not None else 0, f["booking"] or "")
    vencidas = sorted([f for f in filas if f["vencida"]], key=orden)
    por_vencer = sorted([f for f in filas if not f["vencida"]], key=orden)
    resumen = {}
    for f in filas:
        r = resumen.setdefault(f["moneda"], {"vencido": 0.0, "por_vencer": 0.0, "total": 0.0})
        r["vencido" if f["vencida"] else "por_vencer"] += f["total"] or 0
        r["total"] += f["total"] or 0
    orden_mon = {"USD": 0, "MXN": 1, "EUR": 2}
    resumen = dict(sorted(resumen.items(), key=lambda x: (orden_mon.get(x[0], 9), x[0])))
    return {"cliente": cliente, "fecha": hoy.strftime("%d/%m/%Y"), "vencidas": vencidas, "por_vencer": por_vencer,
            "resumen": resumen, "facturas": filas, "contacto": contacto_estado_cuenta()}


def totales_por_moneda(facturas):
    """{moneda: total} en orden USD, MXN, EUR y luego las demás (no se suman monedas distintas)."""
    orden = {"USD": 0, "MXN": 1, "EUR": 2}
    totales = {}
    for f in facturas:
        totales[f["moneda"]] = totales.get(f["moneda"], 0) + (f["total"] or 0)
    return dict(sorted(totales.items(), key=lambda x: (orden.get(x[0], 9), x[0])))


@app.route("/administracion/antiguedad-saldos/enviar-ahora", methods=["POST"])
@login_required
def administracion_antiguedad_saldos_enviar_ahora():
    if not usuario_puede_ver_administracion():
        flash("No tienes permiso para ver Administración.")
        return redirect(url_for("dashboard_plazas_vendedores"))

    seleccionados = set(request.form.getlist("cliente_envio"))
    if not seleccionados:
        flash("No seleccionaste ningún cliente para enviar.")
        return redirect(url_for("administracion_antiguedad_saldos"))

    tiene_resend = bool(os.environ.get("RESEND_API_KEY"))
    tiene_smtp = all((os.environ.get("SMTP_HOST"), os.environ.get("SMTP_PORT"),
                       os.environ.get("SMTP_USUARIO"), os.environ.get("SMTP_PASSWORD")))
    if not (tiene_resend or tiene_smtp):
        flash(
            "Faltan las variables de entorno para poder enviar correos: define RESEND_API_KEY, "
            "o bien SMTP_HOST / SMTP_PORT / SMTP_USUARIO / SMTP_PASSWORD."
        )
        return redirect(url_for("administracion_antiguedad_saldos"))

    try:
        reporte = descargar_antiguedad_saldos_cargolink()
    except RuntimeError as e:
        flash(f"No se pudo preparar el envío: {e}")
        return redirect(url_for("administracion_antiguedad_saldos"))
    copia_correos = obtener_copia_correos_antiguedad_saldos()
    contactos_por_id = obtener_contactos_por_cliente()

    nombre_por_id = {f["id_cliente"]: f["cliente"] for f in reporte["filas"] if f["id_cliente"]}
    fecha_envio = datetime.now(TZ_LOCAL).strftime("%d/%m/%Y")

    enviados = 0
    fallidos = []
    for id_cliente in seleccionados:
        cliente = nombre_por_id.get(id_cliente)
        if not cliente:
            fallidos.append(f"{id_cliente} (no encontrado en el reporte actual)")
            continue
        entrada = contactos_por_id.get(id_cliente)
        if not entrada:
            fallidos.append(f"{cliente} (sin correo en el catálogo de Clientes por Pagar)")
            continue
        nombre_contacto_cliente, correos_cliente = entrada
        correo_principal, *correos_copia_cliente = correos_cliente

        facturas_cliente = [f for f in reporte["facturas"] if f["cliente"] == cliente]
        if not facturas_cliente:
            fallidos.append(f"{cliente} (sin facturas en el reporte actual)")
            continue

        adjuntos = []
        facturas_cliente.sort(key=lambda f: f["dias_vencimiento"] if f["dias_vencimiento"] is not None else 0)
        estado = armar_estado_cuenta(cliente, facturas_cliente)
        pdf_html = render_template("administracion_antiguedad_cliente_pdf.html", estado=estado)
        buffer_pdf = io.BytesIO()
        if pisa.CreatePDF(src=pdf_html, dest=buffer_pdf, encoding="utf-8").err:
            fallidos.append(f"{cliente} (no se pudo generar el PDF)")
        else:
            nombre_pdf = re.sub(r"[^a-zA-Z0-9]+", "_", f"Estado_de_cuenta_{cliente}").strip("_") + ".pdf"
            adjuntos.append((nombre_pdf, buffer_pdf.getvalue()))

        if not adjuntos:
            continue

        cuerpo = render_template(
            "administracion_antiguedad_email.html",
            nombre_contacto=nombre_contacto_cliente or "Cliente", fecha_envio=fecha_envio,
            estado=estado, logo_url=url_for("static", filename="logo_av2.png", _external=True),
        )
        cc_envio = correos_copia_cliente + copia_correos
        try:
            enviar_correo_smtp(correo_principal, f"Estado de cuenta AV2 Logistics · {fecha_envio}", cuerpo, adjuntos=adjuntos, cc=cc_envio)
            enviados += 1
        except RuntimeError as e:
            flash(f"No se pudo enviar: {e}")
            return redirect(url_for("administracion_antiguedad_saldos"))
        except Exception as e:
            fallidos.append(f"{cliente} <{correo_principal}> ({e})")

    mensaje = f"Correos enviados: {enviados}."
    if fallidos:
        mensaje += " No se pudo enviar a: " + "; ".join(fallidos)
    flash(mensaje)
    return redirect(url_for("administracion_antiguedad_saldos"))


@app.route("/administracion/antiguedad-saldos/exportar")
@login_required
def administracion_antiguedad_saldos_exportar():
    if not usuario_puede_ver_administracion():
        flash("No tienes permiso para ver Administración.")
        return redirect(url_for("dashboard_plazas_vendedores"))

    formato = request.args.get("formato")
    if formato not in ("excel", "pdf"):
        flash("Formato de exportación inválido.")
        return redirect(url_for("administracion_antiguedad_saldos"))

    try:
        reporte = descargar_antiguedad_saldos_cargolink()
    except RuntimeError as e:
        flash(f"No se pudo generar la exportación: {e}")
        return redirect(url_for("administracion_antiguedad_saldos"))

    buckets = [(b, ANTIGUEDAD_BUCKET_LABELS[b]) for b in reporte["buckets"]]

    if formato == "excel":
        naranja = PatternFill(fill_type="solid", fgColor="C1502E")
        centrado = Alignment(horizontal="center", vertical="center")
        derecha = Alignment(horizontal="right", vertical="center")

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Estado de cuenta"

        encabezados = ["Cliente", "Moneda"] + [label for _, label in buckets] + ["Total vencido", "Total"]
        for col, encabezado in enumerate(encabezados, start=1):
            celda = ws.cell(row=1, column=col, value=encabezado)
            celda.fill = naranja
            celda.font = Font(bold=True, color="FFFFFF")
            celda.alignment = centrado if col <= 2 else derecha

        for i, f in enumerate(reporte["filas"], start=2):
            ws.cell(row=i, column=1, value=f["cliente"])
            ws.cell(row=i, column=2, value=f["moneda"]).alignment = centrado
            col = 3
            for key, _ in buckets:
                celda = ws.cell(row=i, column=col, value=f[key])
                celda.number_format = "#,##0.00"
                celda.alignment = derecha
                col += 1
            celda = ws.cell(row=i, column=col, value=f["total_vencido"])
            celda.number_format = "#,##0.00"
            celda.alignment = derecha
            col += 1
            celda = ws.cell(row=i, column=col, value=f["total"])
            celda.number_format = "#,##0.00"
            celda.alignment = derecha

        ws.column_dimensions["A"].width = 40
        for i in range(2, len(encabezados) + 1):
            ws.column_dimensions[openpyxl.utils.get_column_letter(i)].width = 13
        # Logo y título arriba de la tabla.
        ws.insert_rows(1, amount=3)
        ws.row_dimensions[1].height = 38
        logo_excel(ws, "A1")
        ws["C1"] = "Estado de cuenta"
        ws["C1"].font = Font(bold=True, size=14)
        ws["C1"].alignment = Alignment(vertical="center")
        ws["C2"] = f"Generado {datetime.now(TZ_LOCAL):%d/%m/%Y %H:%M} · datos de CargoLink"
        ws["C2"].font = Font(size=9, color="6B7280")
        ws.freeze_panes = "A5"

        buffer = io.BytesIO()
        wb.save(buffer)
        buffer.seek(0)
        return send_file(
            buffer, as_attachment=True, download_name="Estado_de_cuenta.xlsx",
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )

    html = render_template(
        "administracion_antiguedad_resumen_pdf.html",
        filas=reporte["filas"], buckets=buckets, generado_en=datetime.now(TZ_LOCAL),
    )
    buffer = io.BytesIO()
    resultado = pisa.CreatePDF(src=html, dest=buffer, encoding="utf-8")
    if resultado.err:
        flash("No se pudo generar el PDF.")
        return redirect(url_for("administracion_antiguedad_saldos"))
    buffer.seek(0)
    return send_file(buffer, as_attachment=True, download_name="Estado_de_cuenta.pdf", mimetype="application/pdf")


def logo_excel(ws, celda="A1", alto=46):
    """Pone el logo de AV2 (static/logo_av2.png) en una hoja de Excel."""
    try:
        from openpyxl.drawing.image import Image as ImagenExcel
        img = ImagenExcel(os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "logo_av2.png"))
        img.width, img.height = int(img.width * alto / img.height), alto
        ws.add_image(img, celda)
    except Exception:
        app.logger.exception("No se pudo poner el logo en el Excel")


@app.route("/administracion/antiguedad-saldos/cliente/exportar")
@login_required
def administracion_antiguedad_saldos_cliente_exportar():
    if not usuario_puede_ver_administracion():
        flash("No tienes permiso para ver Administración.")
        return redirect(url_for("dashboard_plazas_vendedores"))

    formato = request.args.get("formato")
    cliente = request.args.get("cliente")
    moneda = request.args.get("moneda") or None  # sin moneda: todas las monedas del cliente en un solo estado de cuenta
    if formato not in ("excel", "pdf") or not cliente:
        flash("Parámetros inválidos para exportar.")
        return redirect(url_for("administracion_antiguedad_saldos"))

    try:
        reporte = descargar_antiguedad_saldos_cargolink()
    except RuntimeError as e:
        flash(f"No se pudo generar la exportación: {e}")
        return redirect(url_for("administracion_antiguedad_saldos"))

    facturas = [f for f in reporte["facturas"] if f["cliente"] == cliente and (moneda is None or f["moneda"] == moneda)]
    facturas.sort(key=lambda f: f["dias_vencimiento"] if f["dias_vencimiento"] is not None else 0)
    nombre_archivo_base = re.sub(r"[^a-zA-Z0-9]+", "_", f"Estado_de_cuenta_{cliente}" + (f"_{moneda}" if moneda else "")).strip("_")

    estado = armar_estado_cuenta(cliente, facturas)

    if formato == "excel":
        naranja = PatternFill(fill_type="solid", fgColor="C1502E")
        vino = PatternFill(fill_type="solid", fgColor="7A1F1F")
        gris = PatternFill(fill_type="solid", fgColor="F3F4F6")
        blanco = Font(bold=True, color="FFFFFF")
        centrado = Alignment(horizontal="center", vertical="center", wrap_text=True)
        derecha = Alignment(horizontal="right", vertical="center")
        moneda_fmt = "#,##0.00"

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Estado de cuenta"
        ws.row_dimensions[1].height = 38
        logo_excel(ws, "A1")
        ws.merge_cells("D1:M1")
        ws["D1"] = f"Estado de cuenta · {cliente}"
        ws["D1"].font = Font(bold=True, size=14)
        ws["D1"].alignment = Alignment(horizontal="right", vertical="center")

        fila = 3
        for col, t in enumerate(["Divisa", "Total de saldos vencidos", "Total por vencer", "Saldo total"], start=1):
            c = ws.cell(row=fila, column=col, value=t)
            c.fill, c.font, c.alignment = vino, blanco, centrado
        for mon, r in estado["resumen"].items():
            fila += 1
            ws.cell(row=fila, column=1, value=mon).font = Font(bold=True)
            for col, k in ((2, "vencido"), (3, "por_vencer"), (4, "total")):
                c = ws.cell(row=fila, column=col, value=r[k])
                c.number_format = moneda_fmt
                if k == "vencido":
                    c.font = Font(bold=True, color="B91C1C")

        encabezados = ["Booking", "Referencia de cliente", "Contenedor", "Demoras", "ATD", "ETA", "Fecha de vencimiento",
                       "Días transcurridos", "Factura", "Fecha factura", "Días de crédito", "Divisa", "Importe"]

        def seccion(titulo, filas, fila):
            fila += 2
            ws.cell(row=fila, column=1, value=titulo).font = Font(bold=True, size=11)
            fila += 1
            for col, t in enumerate(encabezados, start=1):
                c = ws.cell(row=fila, column=col, value=t)
                c.fill, c.font, c.alignment = naranja, blanco, centrado
            if not filas:
                fila += 1
                ws.cell(row=fila, column=1, value="Sin documentos.").font = Font(italic=True, color="6B7280")
                return fila
            for f in filas:
                fila += 1
                valores = [f["booking"], f["referencia"] or "—", f["contenedor"] or "—", "Sí" if f["demoras"] else "No", f["atd"] or "—", f["eta"] or "—",
                           f["vencimiento"], f["dias_transcurridos"], f["folio"], f["fecha_factura"], f["dias_credito"], f["moneda"], f["total"]]
                color = "B91C1C" if f["vencida"] else "15803D"  # vencido en rojo, por vencer en verde
                for col, v in enumerate(valores, start=1):
                    c = ws.cell(row=fila, column=col, value=v)
                    c.font = Font(color=color)
                    if 4 <= col <= 12:
                        c.alignment = Alignment(horizontal="center")
                    if col == 13:
                        c.number_format = moneda_fmt
            for mon in sorted({f["moneda"] for f in filas}):
                fila += 1
                ws.cell(row=fila, column=10, value=f"Saldo total {mon} {'vencido' if filas[0]['vencida'] else 'por vencer'}").font = Font(bold=True)
                c = ws.cell(row=fila, column=13, value=sum(x["total"] for x in filas if x["moneda"] == mon))
                c.number_format, c.font = moneda_fmt, Font(bold=True)
                for col in range(1, 14):
                    ws.cell(row=fila, column=col).fill = gris
            return fila

        fila = seccion(f"Información detallada de los documentos vencidos hasta {estado['fecha']}", estado["vencidas"], fila)
        fila = seccion("Información detallada de los documentos por vencer", estado["por_vencer"], fila)

        c = estado["contacto"]
        fila += 2
        ws.cell(row=fila, column=1, value="Para cualquier aclaración o para programar su pago, comuníquese con:").font = Font(bold=True)
        fila += 1
        ws.cell(row=fila, column=1, value=" · ".join(x for x in [c.get("nombre") or "Departamento de Cobranza, AV2 Logistics", c.get("puesto"),
                                                               ("Tel. " + c["telefono"]) if c.get("telefono") else None, c.get("correo")] if x))

        for col, ancho in zip("ABCDEFGHIJKLM", [16, 18, 26, 9, 11, 11, 13, 11, 9, 12, 9, 7, 14]):
            ws.column_dimensions[col].width = ancho

        buffer = io.BytesIO()
        wb.save(buffer)
        buffer.seek(0)
        return send_file(
            buffer, as_attachment=True, download_name=f"{nombre_archivo_base}.xlsx",
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )

    html = render_template("administracion_antiguedad_cliente_pdf.html", estado=estado)
    buffer = io.BytesIO()
    resultado = pisa.CreatePDF(src=html, dest=buffer, encoding="utf-8")
    if resultado.err:
        flash("No se pudo generar el PDF.")
        return redirect(url_for("administracion_antiguedad_saldos"))
    buffer.seek(0)
    return send_file(buffer, as_attachment=True, download_name=f"{nombre_archivo_base}.pdf", mimetype="application/pdf")


@app.route("/antiguedad-saldos-egresos")
@login_required
def antiguedad_saldos_egresos():
    if not usuario_puede_ver_antiguedad_saldos():
        flash("No tienes permiso para ver Antigüedad de Saldos.")
        return redirect(url_for("dashboard_plazas_vendedores"))

    db = get_db()
    facturas_rows = db.execute("""
        SELECT proveedor, id_proveedor, moneda, cliente, factura_cliente, estatus, referencia_booking, factura,
               fecha_factura, vencimiento,
               monto_factura, por_vencer, dias_0_7, dias_8_14, dias_15_21, dias_22_28, dias_29_35, mas_36, total, generado_en
        FROM antiguedad_saldos_egresos
        ORDER BY proveedor, moneda, vencimiento
    """).fetchall()
    generado_en_raw = db.execute("SELECT max(generado_en) AS g FROM antiguedad_saldos_egresos").fetchone()["g"]
    generado_en = generado_en_raw.astimezone(TZ_LOCAL) if generado_en_raw else None
    ingresos_rows = db.execute("""
        SELECT cliente, booking, folio, fecha_factura, vencimiento, dias_vencimiento, moneda, total
        FROM antiguedad_saldos_ingresos
    """).fetchall()
    db.close()

    buckets = [(b, ANTIGUEDAD_EGRESOS_BUCKET_LABELS[b]) for b in ANTIGUEDAD_EGRESOS_BUCKETS]

    facturas = []
    for f in facturas_rows:
        f = dict(f)
        for campo in (*ANTIGUEDAD_EGRESOS_BUCKETS, "total", "monto_factura"):
            f[campo] = float(f[campo] or 0)
        f["vencido"] = sum(f[b] for b in ANTIGUEDAD_EGRESOS_BUCKETS if b != "por_vencer")
        f["pagado"] = max(f["monto_factura"] - f["total"], 0.0)
        facturas.append(f)

    por_proveedor_moneda = {}
    orden = []
    for f in facturas:
        clave = (f["proveedor"], f["moneda"])
        if clave not in por_proveedor_moneda:
            por_proveedor_moneda[clave] = {
                "proveedor": f["proveedor"], "moneda": f["moneda"],
                **{b: 0.0 for b in ANTIGUEDAD_EGRESOS_BUCKETS}, "vencido": 0.0, "total": 0.0,
            }
            orden.append(clave)
        agg = por_proveedor_moneda[clave]
        for b in ANTIGUEDAD_EGRESOS_BUCKETS:
            agg[b] += float(f[b] or 0)
        agg["vencido"] += f["vencido"]
        agg["total"] += float(f["total"] or 0)

    filas = [por_proveedor_moneda[clave] for clave in orden]
    filas.sort(key=lambda r: r["total"], reverse=True)

    # "Agrupada" agrupa por CLIENTE (no por proveedor): una factura de
    # proveedor puede no tener cliente ligado (gastos propios, como renta de
    # oficina) — esas se juntan bajo "— (sin cliente)".
    por_cliente_moneda = {}
    orden_cliente = []
    for f in facturas:
        cliente = f["cliente"] or "— (sin cliente)"
        clave = (cliente, f["moneda"])
        if clave not in por_cliente_moneda:
            por_cliente_moneda[clave] = {
                "cliente": cliente, "moneda": f["moneda"],
                **{b: 0.0 for b in ANTIGUEDAD_EGRESOS_BUCKETS}, "vencido": 0.0, "total": 0.0,
            }
            orden_cliente.append(clave)
        agg = por_cliente_moneda[clave]
        for b in ANTIGUEDAD_EGRESOS_BUCKETS:
            agg[b] += float(f[b] or 0)
        agg["vencido"] += f["vencido"]
        agg["total"] += float(f["total"] or 0)

    filas_cliente = [por_cliente_moneda[clave] for clave in orden_cliente]

    clientes_agrupados = {}
    orden_clientes = []
    for f in filas_cliente:
        if f["cliente"] not in clientes_agrupados:
            clientes_agrupados[f["cliente"]] = {"cliente": f["cliente"], "filas": []}
            orden_clientes.append(f["cliente"])
        clientes_agrupados[f["cliente"]]["filas"].append(f)
    grupos = [clientes_agrupados[c] for c in orden_clientes]
    grupos.sort(key=lambda g: sum(f["total"] for f in g["filas"]), reverse=True)

    totales_moneda = {}
    for f in filas:
        totales_moneda[f["moneda"]] = totales_moneda.get(f["moneda"], 0.0) + f["total"]

    monedas_disponibles = sorted(totales_moneda.keys())

    cant_facturadas = sum(1 for f in facturas if f["factura_cliente"])
    cant_no_facturadas = len(facturas) - cant_facturadas
    cant_facturadas_pagadas = sum(
        1 for f in facturas if f["factura_cliente"] and (f["estatus"] or "").strip().upper() == "COBRADA"
    )
    cant_facturadas_sin_pagar = cant_facturadas - cant_facturadas_pagadas

    # Complemento por cliente: bookings de Ingresos → Antigüedad de saldos
    # (lo que debe el cliente) que ya no aparecen en Egresos porque el
    # proveedor de ese booking ya está pagado — CargoLink solo lista ahí
    # saldos pendientes, así que uno saldado simplemente desaparece del
    # reporte. Esto hace visible ese hueco (proveedor pagado, cliente sin
    # cobrar) dentro del detalle por cliente.
    ingresos_por_cliente_norm = {}
    for r in ingresos_rows:
        ingresos_por_cliente_norm.setdefault(normalizar(r["cliente"]), []).append(dict(r))

    bookings_egresos_por_cliente = {}
    for f in facturas:
        if not f["cliente"]:
            continue
        bookings_egresos_por_cliente.setdefault(f["cliente"], set()).add(f["referencia_booking"])

    complemento_por_cliente = {}
    for cliente, bookings_egresos in bookings_egresos_por_cliente.items():
        candidatos = ingresos_por_cliente_norm.get(normalizar(cliente), [])
        faltantes = [r for r in candidatos if r["booking"] not in bookings_egresos]
        if faltantes:
            complemento_por_cliente[cliente] = [
                {
                    "booking": r["booking"], "folio": r["folio"],
                    "fecha_factura": r["fecha_factura"], "vencimiento": r["vencimiento"],
                    "moneda": r["moneda"], "total": float(r["total"] or 0),
                }
                for r in faltantes
            ]

    def bucket_de(f):
        for b in ANTIGUEDAD_EGRESOS_BUCKETS:
            if f[b]:
                return b
        return None

    facturas_json = json.dumps([
        {
            "proveedor": f["proveedor"], "id_proveedor": f["id_proveedor"], "moneda": f["moneda"], "cliente": f["cliente"],
            "factura_cliente": f["factura_cliente"], "estatus": f["estatus"],
            "referencia_booking": f["referencia_booking"], "factura": f["factura"],
            "fecha_factura": f["fecha_factura"].strftime("%Y-%m-%d") if f["fecha_factura"] else None,
            "vencimiento": f["vencimiento"].strftime("%Y-%m-%d") if f["vencimiento"] else None,
            "total": f["total"], "vencido": f["vencido"], "bucket": bucket_de(f),
            "monto_factura": f["monto_factura"], "pagado": f["pagado"],
        }
        for f in facturas
    ]).replace("</", "<\\/")

    complemento_json = json.dumps(complemento_por_cliente).replace("</", "<\\/")

    return render_template(
        "antiguedad_saldos_egresos.html",
        filas=filas, grupos=grupos, buckets=buckets, totales_moneda=totales_moneda,
        monedas_disponibles=monedas_disponibles, facturas_json=facturas_json,
        complemento_json=complemento_json,
        generado_en=generado_en, total_facturas=len(facturas),
        cant_facturadas=cant_facturadas, cant_no_facturadas=cant_no_facturadas,
        cant_facturadas_pagadas=cant_facturadas_pagadas, cant_facturadas_sin_pagar=cant_facturadas_sin_pagar,
    )


@app.route("/antiguedad-saldos-egresos/actualizar", methods=["POST"])
@login_required
def antiguedad_saldos_egresos_actualizar():
    if not usuario_puede_ver_antiguedad_saldos():
        flash("No tienes permiso para ver Antigüedad de Saldos.")
        return redirect(url_for("dashboard_plazas_vendedores"))
    try:
        cantidad = actualizar_antiguedad_saldos_egresos()
        mensaje = f"Antigüedad de saldos (Egresos) actualizada: {cantidad} factura(s) descargadas de CargoLink."
    except RuntimeError as e:
        flash(f"No se pudo actualizar: {e}")
        return redirect(url_for("antiguedad_saldos_egresos"))

    try:
        cantidad_ingresos = actualizar_antiguedad_saldos_ingresos_detalle()
        mensaje += f" Ingresos (para complementar por cliente): {cantidad_ingresos} factura(s)."
    except RuntimeError as e:
        mensaje += f" No se pudo actualizar Ingresos para el complemento por cliente: {e}"

    flash(mensaje)
    return redirect(url_for("antiguedad_saldos_egresos"))


@app.route("/antiguedad-saldos-egresos/pagos-proveedor")
@login_required
def antiguedad_saldos_egresos_pagos_proveedor():
    """Pagos hechos a un proveedor en CargoLink, con la(s) factura(s) que
    cada uno tiene aplicada(s) — el mismo dato que trae el PDF del
    comprobante ("Folio/Fecha/Referencia/Afectación/$ Saldo"), obtenido vía
    API (buscarDocumentosLigadosalPagoProv) en vez de tener que abrir cada
    PDF a mano."""
    if not usuario_puede_ver_antiguedad_saldos():
        return {"error": "Sin permiso"}, 403
    id_proveedor = (request.args.get("id_proveedor") or "").strip()
    if not id_proveedor:
        return {"error": "Falta id_proveedor"}, 400
    try:
        pagos = pagos_con_facturas_ligadas_cargolink(id_proveedor)
    except RuntimeError as e:
        return {"error": str(e)}, 502

    return {"pagos": [
        {
            "fecha": p.get("Fecha"),
            "moneda": p.get("moneda_mov"),
            "monto": p.get("Total"),
            "banco": p.get("Banco"),
            "referencia": p.get("referencia"),
            "usuario": p.get("usuario_pago"),
            "url_pago": f"https://fwd.cargolink.mx/{p['url_pago']}" if p.get("url_pago") else None,
            "facturas_ligadas": [
                {"factura": fl.get("Factura"), "fecha": fl.get("Fecha"), "importe": fl.get("Importe")}
                for fl in (p.get("facturas_ligadas") or [])
            ],
        }
        for p in pagos
    ]}


EXTENSIONES_RECIBO_PERMITIDAS = {"pdf", "png", "jpg", "jpeg"}
TIPOS_MIME_RECIBO = {"pdf": "application/pdf", "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg"}


@app.route("/administracion/recibos-pago", methods=["GET", "POST"])
@administracion_o_admin_required
def administracion_recibos_pago():
    db = get_db()
    if request.method == "POST":
        archivos = [a for a in request.files.getlist("recibos") if a and a.filename]
        if not archivos:
            flash("Selecciona al menos un archivo.")
            db.close()
            return redirect(url_for("administracion_recibos_pago"))

        try:
            proveedores = obtener_proveedores_cargolink()
        except RuntimeError as e:
            flash(f"No se pudo consultar el catálogo de proveedores en CargoLink: {e}")
            db.close()
            return redirect(url_for("administracion_recibos_pago"))

        procesados, con_error, duplicados = 0, 0, 0
        huellas_lote = set()
        conexion = None
        pagos_por_ventana = {}
        for archivo in archivos:
            nombre = archivo.filename
            extension = nombre.rsplit(".", 1)[-1].lower() if "." in nombre else ""
            if extension not in EXTENSIONES_RECIBO_PERMITIDAS:
                flash(f"{nombre}: formato no soportado (usa PDF, PNG o JPG).")
                con_error += 1
                continue
            contenido = archivo.read()
            tipo_mime = TIPOS_MIME_RECIBO[extension]
            huella = hashlib.sha256(contenido).hexdigest()
            if huella in huellas_lote:
                flash(f"{nombre}: viene repetido en esta misma carga; se subió solo una vez.")
                duplicados += 1
                continue
            previo = db.execute("""
                SELECT id, nombre_archivo, estatus, creado_en FROM recibos_pago_procesados
                WHERE hash_archivo = %s ORDER BY id LIMIT 1
            """, (huella,)).fetchone()
            if previo:
                flash(f"{nombre}: este archivo ya se había subido el {hora_mx(previo['creado_en'], '%d/%m/%Y %H:%M')} "
                      f"como «{previo['nombre_archivo']}» (recibo #{previo['id']}, {previo['estatus']}). No se volvió a subir.")
                duplicados += 1
                continue
            huellas_lote.add(huella)

            try:
                extraido = extraer_datos_recibo_ia(nombre, contenido, tipo_mime)
                if es_traspaso_propio(extraido["proveedor"], nombre):
                    candidatos_proveedor, id_proveedor_elegido, candidatos_pago, id_pago_elegido, origen = [], None, [], None, None
                    mensaje_recibo = None
                    estatus = "traspaso"
                else:
                    if conexion is None:
                        conexion = list(_conectar_pagos_cargolink())
                    # Todos los pagos del periodo se bajan una sola vez por
                    # ventana (los recibos de una subida suelen ser del mismo día).
                    ventana = ventana_recibo(extraido["fecha"])
                    if ventana[0] and ventana not in pagos_por_ventana:
                        pagos_por_ventana[ventana] = descargar_pagos_cargolink(ventana[0], ventana[1], conexion, presupuesto_segundos=25)[0]
                    candidatos_proveedor, id_proveedor_elegido, candidatos_pago, id_pago_elegido, origen = cotejar_recibo_pago(
                        extraido["monto"], extraido["moneda"], extraido["proveedor"], extraido["fecha"], nombre,
                        proveedores, rfc=extraido["rfc"], conexion=conexion, pagos_periodo=pagos_por_ventana.get(ventana),
                    )
                    estatus = "pendiente"
                    mensaje_recibo = None
                    if not id_pago_elegido:
                        previo = pago_recurrente_anterior(
                            extraido["monto"], extraido["moneda"], extraido["fecha"], id_proveedor_elegido, pagos_por_ventana.get(ventana)
                        )
                        if previo:
                            mensaje_recibo = (f"Pago recurrente: el anterior de este monto fue el pago {previo['Id']} del "
                                              f"{fecha_cargolink(previo['Fecha'])}. Falta capturar el de este periodo en CargoLink.")
                    if id_pago_elegido and db.execute(
                        "SELECT 1 FROM recibos_pago_procesados WHERE id_pago_elegido = %s AND estatus IN ('pendiente', 'adjuntado')",
                        (id_pago_elegido,),
                    ).fetchone():
                        id_pago_elegido = None  # ese pago ya está ligado a otro recibo (archivo repetido)

                db.execute("""
                    INSERT INTO recibos_pago_procesados
                        (nombre_archivo, contenido_archivo, tipo_mime, monto_extraido, moneda_extraida,
                         proveedor_extraido, fecha_extraida, candidatos_proveedor, candidatos_pago,
                         id_proveedor_elegido, id_pago_elegido, estatus, creado_por_user_id,
                         rfc_extraido, referencia_extraida, origen_coincidencia, mensaje, monto_verificado, hash_archivo)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """, (
                    nombre, contenido, tipo_mime, extraido["monto"], extraido["moneda"],
                    extraido["proveedor"], extraido["fecha"], json.dumps(candidatos_proveedor),
                    json.dumps(candidatos_pago), id_proveedor_elegido, id_pago_elegido, estatus,
                    session.get("usuario_id"), extraido["rfc"], extraido["referencia"], origen, mensaje_recibo,
                    verificar_monto_en_pdf(contenido, tipo_mime, extraido["monto"]), huella,
                ))
                db.commit()
                procesados += 1
            except RuntimeError as e:
                db.execute("""
                    INSERT INTO recibos_pago_procesados
                        (nombre_archivo, contenido_archivo, tipo_mime, estatus, mensaje, creado_por_user_id, hash_archivo)
                    VALUES (%s, %s, %s, 'error', %s, %s, %s)
                """, (nombre, contenido, tipo_mime, str(e), session.get("usuario_id"), huella))
                db.commit()
                con_error += 1

        mensaje = f"{procesados} recibo(s) procesado(s)."
        if duplicados:
            mensaje += f" {duplicados} no se subieron por estar repetidos."
        if con_error:
            mensaje += f" {con_error} con error."
        flash(mensaje)
        db.close()
        return redirect(url_for("administracion_recibos_pago"))

    recibos = db.execute("""
        SELECT id, nombre_archivo, monto_extraido, moneda_extraida, proveedor_extraido, fecha_extraida,
               candidatos_proveedor, candidatos_pago, id_proveedor_elegido, id_pago_elegido, estatus, mensaje, creado_en,
               rfc_extraido, referencia_extraida, origen_coincidencia, monto_verificado
        FROM recibos_pago_procesados ORDER BY creado_en DESC LIMIT 1000
    """).fetchall()
    db.close()
    estadisticas = estadisticas_recibos_pago(recibos)
    return render_template("administracion_recibos_pago.html", recibos=recibos, est=estadisticas)


# Categorías de la pantalla de Recibos de pago, en el orden en que se muestran.
# (clave, título, qué hacer) — la misma clave se usa para filtrar la tabla.
CATEGORIAS_RECIBO = [
    ("listo", "Listos para adjuntar", "Coinciden exacto con un pago del proveedor: adjúntalos en bloque."),
    ("propuesto", "Propuestos (revisar)", "Por fecha y monto, suma de pagos o monto aproximado: confirma uno por uno."),
    ("ya_cargolink", "Ya en CargoLink", "Su pago ya tiene comprobante (alguien lo adjuntó): márcalos como conciliados."),
    ("recurrente", "Recurrentes sin capturar", "Se pagan seguido con el mismo monto (sueldos, rentas, cuotas): pide a CxP capturar el de este periodo."),
    ("espera", "Esperando captura", "El pago aún no existe en CargoLink: CxP debe capturarlo."),
    ("sin_proveedor", "Proveedor no reconocido", "No hay proveedor ni pago con ese monto: elige el proveedor o dalo de alta."),
    ("duplicado", "Duplicados", "Mismo pago que otro recibo (archivo subido dos veces): elimínalos."),
    ("traspaso", "Traspasos propios", "Entre cuentas de AV2: no llevan comprobante en Pagos."),
    ("error", "Con error", "Falló la lectura o el adjunto: revisa el mensaje."),
    ("hecho", "Adjuntados / conciliados", "Terminados."),
]
CATEGORIAS_PENDIENTES = ("listo", "propuesto", "recurrente", "espera", "sin_proveedor")


def recibo_ya_adjuntado_mismo_archivo(db, recibo_id):
    """Si OTRO recibo con el mismo archivo (misma huella) ya está adjuntado
    o conciliado, lo regresa (id, estatus, id_pago_elegido); si no, None."""
    return db.execute("""
        SELECT o.id, o.estatus, o.id_pago_elegido
        FROM recibos_pago_procesados r
        JOIN recibos_pago_procesados o ON o.hash_archivo = r.hash_archivo AND o.id <> r.id
        WHERE r.id = %s AND o.estatus IN ('adjuntado', 'conciliado')
        ORDER BY o.id LIMIT 1
    """, (recibo_id,)).fetchone()


def categoria_recibo(r):
    estatus = r["estatus"]
    if estatus in ("adjuntado", "conciliado"):
        return "hecho"
    if estatus in ("traspaso", "error", "descartado"):
        return estatus
    mensaje = r.get("mensaje") or ""
    if r["id_pago_elegido"]:
        return "propuesto" if r.get("origen_coincidencia") in ("fecha_monto", "suma", "aproximado") else "listo"
    if mensaje.startswith("Posible duplicado"):
        return "duplicado"
    if pago_ya_con_comprobante(r):
        return "ya_cargolink"
    if mensaje.startswith("Pago recurrente"):
        return "recurrente"
    if not r["id_proveedor_elegido"]:
        return "sin_proveedor"
    return "espera"


def estadisticas_recibos_pago(recibos):
    """Agrega a cada recibo su 'categoria' y 'dias' (antigüedad desde la
    fecha del pago) y arma el resumen: por categoría (número, montos por
    moneda, el más antiguo), antigüedad de lo pendiente y proveedores con
    más pendientes — para decidir qué atender primero."""
    hoy = datetime.now(TZ_LOCAL).date()
    cats = {c: {"clave": c, "titulo": t, "accion": a, "n": 0, "montos": {}, "max_dias": 0} for c, t, a in CATEGORIAS_RECIBO}
    edades = {"0–7 días": 0, "8–30 días": 0, "31–60 días": 0, "Más de 60 días": 0}
    proveedores = {}
    pendientes = {"n": 0, "montos": {}}
    for r in recibos:
        cat = categoria_recibo(r)
        r["categoria"] = cat
        r["dias"] = (hoy - r["fecha_extraida"]).days if r["fecha_extraida"] else None
        if cat not in cats:
            continue
        c = cats[cat]
        c["n"] += 1
        monto = float(r["monto_extraido"] or 0)
        if r["moneda_extraida"]:
            c["montos"][r["moneda_extraida"]] = c["montos"].get(r["moneda_extraida"], 0) + monto
        if r["dias"] is not None:
            c["max_dias"] = max(c["max_dias"], r["dias"])
        if cat in CATEGORIAS_PENDIENTES:
            pendientes["n"] += 1
            if r["moneda_extraida"]:
                pendientes["montos"][r["moneda_extraida"]] = pendientes["montos"].get(r["moneda_extraida"], 0) + monto
            d = r["dias"] or 0
            edades["0–7 días" if d <= 7 else "8–30 días" if d <= 30 else "31–60 días" if d <= 60 else "Más de 60 días"] += 1
            if cat in ("recurrente", "espera", "sin_proveedor"):
                nombre = (r["proveedor_extraido"] or r["nombre_archivo"] or "—").strip()[:45]
                pv = proveedores.setdefault(nombre, {"nombre": nombre, "n": 0, "montos": {}})
                pv["n"] += 1
                if r["moneda_extraida"]:
                    pv["montos"][r["moneda_extraida"]] = pv["montos"].get(r["moneda_extraida"], 0) + monto
    return {
        "categorias": [cats[c] for c, _, _ in CATEGORIAS_RECIBO],
        "por_clave": cats,
        "pendientes": pendientes,
        "edades": edades,
        "top_proveedores": sorted(proveedores.values(), key=lambda p: -p["n"])[:6],
    }


@app.route("/administracion/recibos-pago/<int:recibo_id>/archivo")
@administracion_o_admin_required
def administracion_recibos_pago_archivo(recibo_id):
    """Abre (en el navegador, no descarga) el PDF/imagen del recibo subido."""
    db = get_db()
    r = db.execute("SELECT nombre_archivo, contenido_archivo, tipo_mime FROM recibos_pago_procesados WHERE id = %s", (recibo_id,)).fetchone()
    db.close()
    if r is None:
        return "Recibo no encontrado", 404
    return send_file(io.BytesIO(bytes(r["contenido_archivo"])), mimetype=r["tipo_mime"],
                     as_attachment=False, download_name=r["nombre_archivo"])


@app.route("/administracion/recibos-pago/comprobante-cargolink")
@administracion_o_admin_required
def administracion_recibos_pago_comprobante_cargolink():
    """Muestra el comprobante que un pago YA tiene adjunto en CargoLink, para
    compararlo con el recibo. Solo lectura; solo rutas PDF_PAGOS/<hash>.pdf."""
    ruta = request.args.get("ruta", "")
    if not re.fullmatch(r"PDF_PAGOS/[A-Za-z0-9_\-]+\.(pdf|png|jpe?g)", ruta):
        return "Ruta no válida", 400
    try:
        sesion, headers, _ = _conectar_pagos_cargolink()
        resp = sesion.get(f"https://fwd.cargolink.mx/{ruta}", headers=headers, timeout=60)
    except (RuntimeError, requests.RequestException) as e:
        return f"No se pudo consultar CargoLink: {e}", 502
    if resp.status_code != 200:
        return "CargoLink no regresó el comprobante.", 502
    return send_file(io.BytesIO(resp.content), mimetype=resp.headers.get("content-type", "application/pdf").split(";")[0],
                     as_attachment=False, download_name=ruta.rsplit("/", 1)[-1])


@app.route("/administracion/recibos-pago/<int:recibo_id>/reasignar-proveedor", methods=["POST"])
@administracion_o_admin_required
def administracion_recibos_pago_reasignar_proveedor(recibo_id):
    id_proveedor = request.form.get("id_proveedor", "").strip()
    db = get_db()
    recibo = db.execute("SELECT fecha_extraida, moneda_extraida, monto_extraido FROM recibos_pago_procesados WHERE id = %s", (recibo_id,)).fetchone()
    if recibo is None or not id_proveedor:
        db.close()
        return redirect(url_for("administracion_recibos_pago"))

    try:
        conexion = list(_conectar_pagos_cargolink())
        candidatos_pago = buscar_pagos_proveedor_cargolink(
            id_proveedor, _fecha_txt(recibo["fecha_extraida"]), dias_ventana=RECIBO_PAGO_DIAS_ANTES,
            dias_despues=RECIBO_PAGO_DIAS_DESPUES, conexion=conexion,
        )
        coincidencias = [
            p for p in candidatos_pago
            if _mismo_monto(p, recibo["monto_extraido"], recibo["moneda_extraida"]) and not p.get("url_pago")
        ]
        id_pago_elegido = coincidencias[0]["Id"] if len(coincidencias) == 1 else None
        db.execute("""
            UPDATE recibos_pago_procesados
            SET id_proveedor_elegido = %s, candidatos_pago = %s, id_pago_elegido = %s,
                origen_coincidencia = 'proveedor', proveedor_manual = true, mensaje = NULL
            WHERE id = %s
        """, (id_proveedor, json.dumps(candidatos_pago), id_pago_elegido, recibo_id))
        db.commit()
    except RuntimeError as e:
        flash(f"No se pudo buscar los pagos de ese proveedor: {e}")
    db.close()
    return redirect(url_for("administracion_recibos_pago"))


@app.route("/administracion/recibos-pago/<int:recibo_id>/confirmar", methods=["POST"])
@administracion_o_admin_required
def administracion_recibos_pago_confirmar(recibo_id):
    id_pago = request.form.get("id_pago", "").strip()
    db = get_db()
    recibo = db.execute(
        "SELECT nombre_archivo, contenido_archivo, tipo_mime FROM recibos_pago_procesados WHERE id = %s", (recibo_id,)
    ).fetchone()
    if recibo is None:
        db.close()
        return redirect(url_for("administracion_recibos_pago"))
    if not id_pago:
        flash("Elige a qué pago de CargoLink corresponde este recibo antes de confirmar.")
        db.close()
        return redirect(url_for("administracion_recibos_pago"))
    otro = recibo_ya_adjuntado_mismo_archivo(db, recibo_id)
    if otro:
        flash(f"No se adjuntó: este mismo archivo ya está {otro['estatus']} en el pago {otro['id_pago_elegido']} (recibo #{otro['id']}).")
        db.execute("UPDATE recibos_pago_procesados SET mensaje = %s, id_pago_elegido = NULL WHERE id = %s",
                   (f"Posible duplicado: este mismo archivo ya está {otro['estatus']} en el pago {otro['id_pago_elegido']} (recibo #{otro['id']}).", recibo_id))
        db.commit()
        db.close()
        return redirect(url_for("administracion_recibos_pago"))

    try:
        # Una suma de pagos llega como "id1,id2,...": el recibo se adjunta a cada uno.
        for id_unico in [x.strip() for x in id_pago.split(",") if x.strip()]:
            adjuntar_comprobante_pago_cargolink(id_unico, recibo["nombre_archivo"], bytes(recibo["contenido_archivo"]), recibo["tipo_mime"])
        db.execute("""
            UPDATE recibos_pago_procesados
            SET estatus = 'adjuntado', id_pago_elegido = %s, procesado_en = now()
            WHERE id = %s
        """, (id_pago, recibo_id))
        db.commit()
        flash(f"Comprobante adjuntado en CargoLink (pago {id_pago}).")
    except RuntimeError as e:
        db.execute("UPDATE recibos_pago_procesados SET estatus = 'error', mensaje = %s WHERE id = %s", (str(e), recibo_id))
        db.commit()
        flash(f"No se pudo adjuntar el comprobante en CargoLink: {e}")
    db.close()
    return redirect(url_for("administracion_recibos_pago"))


@app.route("/administracion/recibos-pago/volver-a-buscar", methods=["POST"])
@administracion_o_admin_required
def administracion_recibos_pago_volver_a_buscar():
    """Vuelve a cotejar todos los recibos pendientes (también revalida los
    que ya tenían coincidencia) — para cuando Cuentas por pagar ya registró
    el pago en CargoLink después de que se subió el recibo. Solo lee CargoLink."""
    db = get_db()
    # Primero lo que lleva más tiempo sin revisarse: así cada clic avanza
    # aunque CargoLink no alcance a responder todo en un solo intento.
    pendientes = db.execute("""
        SELECT id, nombre_archivo, monto_extraido, moneda_extraida, proveedor_extraido, fecha_extraida,
               rfc_extraido, id_proveedor_elegido, proveedor_manual, monto_verificado, tipo_mime,
               CASE WHEN monto_verificado IS NULL THEN contenido_archivo END AS contenido_archivo
        FROM recibos_pago_procesados
        WHERE estatus = 'pendiente' AND monto_extraido IS NOT NULL
        ORDER BY creado_en ASC LIMIT 300
    """).fetchall()
    # Un pago de CargoLink solo puede llevar un comprobante: si otro recibo
    # (p.ej. el mismo PDF subido dos veces) ya lo tiene, no se vuelve a proponer.
    usados = {
        r["id_pago_elegido"]: r["id"] for r in db.execute("""
            SELECT id, id_pago_elegido FROM recibos_pago_procesados
            WHERE id_pago_elegido IS NOT NULL AND estatus = 'adjuntado'
        """).fetchall()
    }
    exactos, propuestos, aproximados, traspasos, duplicados = 0, 0, 0, 0, 0
    # Copias pendientes de un archivo que ya se adjuntó/concilió en otro recibo.
    mismo_archivo = {
        f["id_pendiente"]: f for f in db.execute("""
            SELECT DISTINCT ON (r.id) r.id AS id_pendiente, o.id, o.estatus, o.id_pago_elegido
            FROM recibos_pago_procesados r
            JOIN recibos_pago_procesados o ON o.hash_archivo = r.hash_archivo AND o.id <> r.id
            WHERE r.estatus = 'pendiente' AND o.estatus IN ('adjuntado', 'conciliado')
            ORDER BY r.id, o.id
        """).fetchall()
    }
    try:
        proveedores = obtener_proveedores_cargolink() if pendientes else []
        conexion = list(_conectar_pagos_cargolink()) if pendientes else None

        por_revisar = []
        for r in pendientes:
            if es_traspaso_propio(r["proveedor_extraido"], r["nombre_archivo"]):
                db.execute("UPDATE recibos_pago_procesados SET estatus = 'traspaso', id_pago_elegido = NULL WHERE id = %s", (r["id"],))
                traspasos += 1
            else:
                por_revisar.append(r)

        # Se bajan TODOS los pagos del periodo una sola vez (en paralelo) y
        # el cotejo se hace aquí — mucho más rápido que proveedor por proveedor.
        ventanas = [ventana_recibo(r["fecha_extraida"]) for r in por_revisar]
        ventanas = [v for v in ventanas if v[0]]
        pagos_periodo, completo = ([], True)
        if ventanas:
            # 35 días extra hacia atrás para reconocer pagos recurrentes anteriores.
            desde_hist = (datetime.strptime(min(v[0] for v in ventanas), "%Y-%m-%d").date() - timedelta(days=35)).isoformat()
            pagos_periodo, completo = descargar_pagos_cargolink(
                desde_hist, max(v[1] for v in ventanas), conexion, presupuesto_segundos=35
            )

        cambios, verificados = [], []
        for r in por_revisar:
            candidatos_proveedor, id_prov, candidatos_pago, id_pago, origen = cotejar_recibo_pago(
                r["monto_extraido"], r["moneda_extraida"], r["proveedor_extraido"], r["fecha_extraida"],
                r["nombre_archivo"], proveedores, rfc=r["rfc_extraido"],
                id_proveedor_fijo=r["id_proveedor_elegido"] if r["proveedor_manual"] else None,
                conexion=conexion, pagos_periodo=pagos_periodo,
            )
            if not id_pago and not completo:
                continue  # faltaron páginas de CargoLink: no se marca como "no encontrado"
            mensaje = None
            ya_conciliado = pago_ya_con_comprobante({
                "fecha_extraida": r["fecha_extraida"], "candidatos_pago": candidatos_pago, "monto_extraido": r["monto_extraido"],
                "moneda_extraida": r["moneda_extraida"], "nombre_archivo": r["nombre_archivo"],
            })
            if not id_pago and not ya_conciliado:
                previo = pago_recurrente_anterior(r["monto_extraido"], r["moneda_extraida"], r["fecha_extraida"], id_prov, pagos_periodo)
                if previo:
                    mensaje = (f"Pago recurrente: el anterior de este monto fue el pago {previo['Id']} del "
                               f"{fecha_cargolink(previo['Fecha'])}. Falta capturar el de este periodo en CargoLink.")
            if r["monto_verificado"] is None and r["contenido_archivo"] is not None:
                verificados.append((verificar_monto_en_pdf(r["contenido_archivo"], r["tipo_mime"], r["monto_extraido"]), r["id"]))
            if r["id"] in mismo_archivo:
                otro = mismo_archivo[r["id"]]
                mensaje = f"Posible duplicado: este mismo archivo ya está {otro['estatus']} en el pago {otro['id_pago_elegido']} (recibo #{otro['id']})."
                id_pago = None
                duplicados += 1
            elif id_pago and id_pago in usados:
                mensaje = f"Posible duplicado: el pago {id_pago} ya está ligado al recibo #{usados[id_pago]}."
                id_pago = None
                duplicados += 1
            elif id_pago:
                usados[id_pago] = r["id"]
                if origen == "proveedor":
                    exactos += 1
                elif origen in ("suma", "aproximado"):
                    aproximados += 1
                else:
                    propuestos += 1
            cambios.append((json.dumps(candidatos_proveedor), id_prov, json.dumps(candidatos_pago), id_pago, mensaje, origen, r["id"]))
        if cambios:
            with db.cursor() as cur:
                cur.executemany("""
                    UPDATE recibos_pago_procesados
                    SET candidatos_proveedor = %s, id_proveedor_elegido = %s, candidatos_pago = %s, id_pago_elegido = %s, mensaje = %s,
                        origen_coincidencia = %s, revisado_en = now()
                    WHERE id = %s
                """, cambios)
        if verificados:
            with db.cursor() as cur:
                cur.executemany("UPDATE recibos_pago_procesados SET monto_verificado = %s WHERE id = %s", verificados)
        db.commit()
        msg = (f"Revisé {len(pendientes)} recibo(s) contra {len(pagos_periodo)} pagos de CargoLink: "
               f"{exactos} coinciden por proveedor, {propuestos} propuestos por fecha y monto"
               f" y {aproximados} por suma o monto aproximado.")
        if duplicados:
            msg += f" {duplicados} parecen duplicados (mismo archivo ya adjuntado o mismo pago que otro recibo)."
        if traspasos:
            msg += f" {traspasos} marcado(s) como traspaso entre cuentas propias."
        if not completo:
            msg += " CargoLink no respondió todas las páginas a tiempo: presiona otra vez para completar."
        flash(msg)
    except RuntimeError as e:
        db.commit()
        flash(f"No se pudo consultar CargoLink: {e}")
    db.close()
    return redirect(url_for("administracion_recibos_pago"))


def pago_ya_con_comprobante(recibo, usados=None):
    """Entre los pagos candidatos guardados de un recibo, el de mismo monto
    y moneda que YA tiene comprobante en CargoLink (el más cercano a la
    fecha). Si existe, ese recibo muy probablemente ya se adjuntó a mano."""
    usados = usados or {}
    fecha = _fecha_txt(recibo["fecha_extraida"]) or ""
    opciones = [
        p for p in (recibo["candidatos_pago"] or [])
        if p.get("url_pago") and _mismo_monto(p, recibo["monto_extraido"], recibo["moneda_extraida"])
        and usados.get(p["Id"], recibo["nombre_archivo"]) == recibo["nombre_archivo"]
    ]
    def distancia(p):
        try:
            return abs((datetime.strptime(p["Fecha"][:10], "%Y-%m-%d").date() - datetime.strptime(fecha, "%Y-%m-%d").date()).days)
        except ValueError:
            return 999
    return min(opciones, key=distancia) if opciones else None


@app.route("/administracion/recibos-pago/marcar-conciliados", methods=["POST"])
@administracion_o_admin_required
def administracion_recibos_pago_marcar_conciliados():
    """Marca como 'conciliado' los recibos pendientes cuyo pago (mismo monto
    y moneda) ya tiene comprobante en CargoLink. Solo cambia el estatus en
    esta app — no toca CargoLink. Cada pago se usa para un solo recibo
    (salvo copias del mismo archivo)."""
    db = get_db()
    pendientes = db.execute("""
        SELECT id, nombre_archivo, monto_extraido, moneda_extraida, fecha_extraida, candidatos_pago
        FROM recibos_pago_procesados
        WHERE estatus = 'pendiente' AND id_pago_elegido IS NULL AND monto_extraido IS NOT NULL
        ORDER BY creado_en ASC
    """).fetchall()
    usados, cambios = {}, []
    for r in pendientes:
        p = pago_ya_con_comprobante(r, usados)
        if p:
            usados[p["Id"]] = r["nombre_archivo"]
            cambios.append((p["Id"], f"Ya tenía comprobante en CargoLink: pago {p['Id']} del {fecha_cargolink(p['Fecha'])} ({p.get('Nombre')}).", r["id"]))
    if cambios:
        with db.cursor() as cur:
            cur.executemany("""
                UPDATE recibos_pago_procesados
                SET estatus = 'conciliado', id_pago_elegido = %s, mensaje = %s, procesado_en = now()
                WHERE id = %s
            """, cambios)
        db.commit()
    flash(f"{len(cambios)} recibo(s) marcados como ya conciliados en CargoLink.")
    db.close()
    return redirect(url_for("administracion_recibos_pago"))


@app.route("/administracion/recibos-pago/adjuntar-coincidencias", methods=["POST"])
@administracion_o_admin_required
def administracion_recibos_pago_adjuntar_coincidencias():
    """Adjunta en CargoLink, de un jalón, todos los recibos pendientes que
    tienen coincidencia exacta (mismo proveedor, monto y moneda, pago sin
    comprobante). Solo se ejecuta con el clic y confirmación del usuario."""
    db = get_db()
    listos = db.execute("""
        SELECT id, nombre_archivo, contenido_archivo, tipo_mime, id_pago_elegido
        FROM recibos_pago_procesados
        WHERE estatus = 'pendiente' AND id_pago_elegido IS NOT NULL AND coalesce(origen_coincidencia, 'proveedor') = 'proveedor'
    """).fetchall()
    ok, fallas, omitidos = 0, 0, 0
    ya_adjuntados = {
        r["id_pago_elegido"] for r in db.execute(
            "SELECT id_pago_elegido FROM recibos_pago_procesados WHERE estatus = 'adjuntado' AND id_pago_elegido IS NOT NULL"
        ).fetchall()
    }
    for r in listos:
        otro = recibo_ya_adjuntado_mismo_archivo(db, r["id"])
        if otro:
            db.execute(
                "UPDATE recibos_pago_procesados SET id_pago_elegido = NULL, mensaje = %s WHERE id = %s",
                (f"Posible duplicado: este mismo archivo ya está {otro['estatus']} en el pago {otro['id_pago_elegido']} (recibo #{otro['id']}).", r["id"]),
            )
            db.commit()
            omitidos += 1
            continue
        if r["id_pago_elegido"] in ya_adjuntados:
            db.execute(
                "UPDATE recibos_pago_procesados SET id_pago_elegido = NULL, mensaje = %s WHERE id = %s",
                (f"Posible duplicado: el pago {r['id_pago_elegido']} ya tiene comprobante desde otro recibo.", r["id"]),
            )
            db.commit()
            omitidos += 1
            continue
        ya_adjuntados.add(r["id_pago_elegido"])
        try:
            adjuntar_comprobante_pago_cargolink(r["id_pago_elegido"], r["nombre_archivo"], bytes(r["contenido_archivo"]), r["tipo_mime"])
            db.execute("UPDATE recibos_pago_procesados SET estatus = 'adjuntado', procesado_en = now() WHERE id = %s", (r["id"],))
            ok += 1
        except RuntimeError as e:
            db.execute("UPDATE recibos_pago_procesados SET estatus = 'error', mensaje = %s WHERE id = %s", (str(e), r["id"]))
            fallas += 1
        db.commit()
    flash(
        f"{ok} comprobante(s) adjuntado(s) en CargoLink."
        + (f" {fallas} con error." if fallas else "")
        + (f" {omitidos} omitido(s) por duplicado." if omitidos else "")
    )
    db.close()
    return redirect(url_for("administracion_recibos_pago"))


@app.route("/administracion/recibos-pago/<int:recibo_id>/descartar", methods=["POST"])
@administracion_o_admin_required
def administracion_recibos_pago_descartar(recibo_id):
    db = get_db()
    db.execute("UPDATE recibos_pago_procesados SET estatus = 'descartado' WHERE id = %s", (recibo_id,))
    db.commit()
    db.close()
    return redirect(url_for("administracion_recibos_pago"))


@app.route("/administracion/recibos-pago/<int:recibo_id>/eliminar", methods=["POST"])
@administracion_o_admin_required
def administracion_recibos_pago_eliminar(recibo_id):
    db = get_db()
    db.execute("DELETE FROM recibos_pago_procesados WHERE id = %s", (recibo_id,))
    db.commit()
    db.close()
    return redirect(url_for("administracion_recibos_pago"))


@app.route("/reportes/por-vendedor")
@reportes_required
def reportes_por_vendedor():
    filas = construir_filas_reportes(plazas_permitidas_usuario(), vendedor_forzado_usuario(), vendedores_permitidos_usuario())
    datos_json = json.dumps(filas).replace("</", "<\\/")
    return render_template("reportes_por_vendedor.html", datos_json=datos_json, hay_datos=len(filas) > 0)


@app.route("/reportes/por-cliente")
@reportes_required
def reportes_por_cliente():
    filas = construir_filas_reportes(plazas_permitidas_usuario(), vendedor_forzado_usuario(), vendedores_permitidos_usuario())
    datos_json = json.dumps(filas).replace("</", "<\\/")
    return render_template("reportes_por_cliente.html", datos_json=datos_json, hay_datos=len(filas) > 0)


@app.route("/reportes/clientes-mensual")
@reportes_required
def reportes_clientes_mensual():
    db = get_db()

    plaza_por_vendedor = {}
    for r in db.execute("SELECT vendedor, plaza FROM catalogo_vendedores"):
        plaza_por_vendedor[normalizar(r["vendedor"])] = r["plaza"]

    # El booking pertenece al cliente (cliente_servicio) sin importar quién
    # de reporte_bookings.vendedor lo vendió — aquí se agrupa por el
    # vendedor ASIGNADO al cliente en asignacion_de_clientes, que es lo que
    # pidió el usuario ("clientes asignados por vendedor"). Se guarda
    # también el set de vendedores reales detrás de cada mes para poder
    # marcar en rojo cuando alguna venta la generó alguien distinto al
    # vendedor asignado actualmente.
    mensual_por_cliente = {}
    for r in db.execute("SELECT mes, vendedor, cliente_servicio, profit FROM reporte_bookings"):
        ckey = normalizar(r["cliente_servicio"])
        if not ckey:
            continue
        por_mes = mensual_por_cliente.setdefault(ckey, {})
        acc = por_mes.setdefault(r["mes"], {"cant": 0, "profit": 0.0, "vendedores": set()})
        acc["cant"] += 1
        acc["profit"] += float(r["profit"])
        acc["vendedores"].add(normalizar(r["vendedor"]))

    filas_clientes = db.execute(
        "SELECT folio, razon_social, vendedor FROM asignacion_de_clientes WHERE vendedor IS NOT NULL ORDER BY vendedor, razon_social"
    ).fetchall()
    db.close()

    plazas_permitidas = plazas_permitidas_usuario()
    vendedor_forzado = vendedor_forzado_usuario()
    vendedor_forzado_norm = normalizar(vendedor_forzado) if vendedor_forzado else None
    vendedores_permitidos = vendedores_permitidos_usuario()
    vendedores_permitidos_norm = {normalizar(v) for v in vendedores_permitidos} if vendedores_permitidos is not None else None
    filas = []
    for r in filas_clientes:
        vkey = normalizar(r["vendedor"])
        ckey = normalizar(r["razon_social"])
        plaza = plaza_por_vendedor.get(vkey, "#N/D")
        if plazas_permitidas is not None and plaza not in plazas_permitidas:
            continue
        if vendedor_forzado_norm is not None and vkey != vendedor_forzado_norm:
            continue
        if vendedores_permitidos_norm is not None and vkey not in vendedores_permitidos_norm:
            continue
        mensual = {}
        for mes, acc in mensual_por_cliente.get(ckey, {}).items():
            mensual[mes] = {
                "cant": acc["cant"],
                "profit": acc["profit"],
                "otroVendedor": bool(acc["vendedores"] - {vkey}),
            }
        filas.append({
            "folio": r["folio"],
            "razonSocial": r["razon_social"],
            "vendedor": r["vendedor"],
            "plaza": plaza,
            "mensual": mensual,
        })

    datos_json = json.dumps(filas).replace("</", "<\\/")
    return render_template("reportes_clientes_mensual.html", datos_json=datos_json, hay_datos=len(filas) > 0)


CRM_NAV = [
    {"grupo": None, "texto": "Inicio", "slug": "inicio"},
    {"grupo": None, "texto": "Resultados", "slug": "resultados"},
    {"grupo": None, "texto": "Booking", "slug": "booking"},
    {"grupo": None, "texto": "Negocios", "slug": "negocios"},
    {"grupo": None, "texto": "Cotizaciones", "slug": "cotizaciones"},
    {"grupo": None, "texto": "Tareas", "slug": "tareas"},
    {"grupo": None, "texto": "Seguimientos", "slug": "seguimientos"},
    {"grupo": "Catálogos", "texto": "Clientes", "slug": "clientes"},
    {"grupo": "Catálogos", "texto": "Grupo", "slug": "grupo"},
    {"grupo": "Catálogos", "texto": "Contactos", "slug": "contactos"},
    {"grupo": "Catálogos", "texto": "Productos", "slug": "productos"},
    {"grupo": "Catálogos", "texto": "Motivos de Pérdida", "slug": "motivos-perdida"},
    {"grupo": "Catálogos", "texto": "Estatus", "slug": "estatus"},
    {"grupo": "Catálogos", "texto": "Estado de la República", "slug": "estado-republica"},
    {"grupo": "Catálogos", "texto": "Etapa del Negocio", "slug": "etapa-negocio"},
    {"grupo": "Catálogos", "texto": "Actividades", "slug": "actividades"},
    {"grupo": "Administración", "texto": "Usuarios", "slug": "usuarios"},
    {"grupo": "Administración", "texto": "Representantes", "slug": "representantes"},
    {"grupo": "Administración", "texto": "Almacenamiento", "slug": "almacenamiento"},
    {"grupo": "Administración", "texto": "Configuración", "slug": "configuracion"},
]

# Todos los catálogos de CRM son solo para administradores, EXCEPTO estos.
CRM_CATALOGOS_ABIERTOS = {"contactos", "clientes"}
CRM_CATALOGOS_SOLO_ADMIN = {
    item["slug"] for item in CRM_NAV if item["grupo"] == "Catálogos" and item["slug"] not in CRM_CATALOGOS_ABIERTOS
}


def crm_catalogo_admin_required(view):
    """Bloquea un catálogo de CRM (ver CRM_CATALOGOS_SOLO_ADMIN) a quien no
    sea administrador — usarlo junto a @crm_required en las rutas
    dedicadas de esos catálogos (Motivos de Pérdida, Actividades, ...).
    El dispatcher genérico /crm/<slug> (crm_seccion) aplica el mismo
    criterio inline, para los catálogos que no tienen ruta propia."""
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not permisos_frescos_usuario().get("es_admin"):
            flash("Ese catálogo es solo para administradores.")
            return redirect(url_for("crm_seccion", slug="inicio"))
        return view(*args, **kwargs)

    return wrapped


def construir_booking_crm(plazas_permitidas=None, fecha_inicio=None, fecha_fin=None, limite=300, vendedor_forzado=None,
                           vendedores_permitidos=None):
    """Detalle a nivel booking para la pantalla CRM → Booking: mismos datos
    (tabla reporte_bookings) y mismo filtro de plazas que Reporte de Ventas,
    pero mostrados fila por fila en vez de agregados. `limite` acota la
    respuesta a los bookings más recientes (o más recientes dentro del rango
    de fechas dado): la tabla puede tener miles de filas y no vale la pena
    paginar/virtualizar solo para esta vista de detalle mientras se define
    si de verdad se necesita ver el histórico completo aquí."""
    db = get_db()
    plaza_por_vendedor = {}
    for r in db.execute("SELECT vendedor, plaza FROM catalogo_vendedores"):
        plaza_por_vendedor[normalizar(r["vendedor"])] = r["plaza"]

    condiciones = []
    parametros = []
    if fecha_inicio:
        condiciones.append("fecha >= %s")
        parametros.append(fecha_inicio)
    if fecha_fin:
        condiciones.append("fecha < (%s::date + interval '1 day')")
        parametros.append(fecha_fin)
    where = f"WHERE {' AND '.join(condiciones)}" if condiciones else ""

    bookings = db.execute(
        "SELECT referencia, fecha, vendedor, ejecutivo, venta_por, cliente_servicio, venta, profit, margen "
        f"FROM reporte_bookings {where} ORDER BY fecha DESC",
        parametros,
    ).fetchall()
    db.close()

    vendedor_forzado_norm = normalizar(vendedor_forzado) if vendedor_forzado else None
    vendedores_permitidos_norm = {normalizar(v) for v in vendedores_permitidos} if vendedores_permitidos is not None else None
    filas = []
    for r in bookings:
        fecha = r["fecha"]
        if fecha is None:
            continue
        vkey = normalizar(r["vendedor"])
        plaza = plaza_por_vendedor.get(vkey, "#N/D")
        if plazas_permitidas is not None and plaza not in plazas_permitidas:
            continue
        if vendedor_forzado_norm is not None and vkey != vendedor_forzado_norm:
            continue
        if vendedores_permitidos_norm is not None and vkey not in vendedores_permitidos_norm:
            continue
        filas.append({
            "referencia": r["referencia"] or "#N/D",
            "fecha": fecha.astimezone(TZ_LOCAL).strftime("%Y-%m-%d"),
            "plaza": plaza,
            "vendedor": r["vendedor"] or "#N/D",
            "ejecutivo": normalizar(r["ejecutivo"]) or "#N/D",
            "venta_por": r["venta_por"] or "Sin tipo",
            "cliente_servicio": r["cliente_servicio"] or "Sin cliente",
            "venta": round(float(r["venta"]), 2),
            "profit": round(float(r["profit"]), 2),
            "margen": round(float(r["margen"]), 2),
        })
    total = len(filas)
    return filas[:limite], total


def construir_clientes_crm(plazas_permitidas=None, vendedor_forzado=None, desarrollador_forzado=None,
                            vendedores_permitidos=None, desarrolladores_permitidos=None):
    """Cliente + vendedor + desarrollador asignado para CRM → Clientes:
    misma fuente (asignacion_de_clientes) y filtro de plazas que Reportes →
    Clientes Asignados, pero solo con las columnas que pidió mostrar aquí.
    También trae si el cliente tiene bookings reales (reporte_bookings,
    casados por nombre) y si tiene cotizaciones reales (crm_cotizaciones,
    por cliente_folio) — Tareas todavía no tiene una fuente de datos
    conectada, así que no se puede calcular aquí."""
    db = get_db()
    plaza_por_vendedor = {}
    for r in db.execute("SELECT vendedor, plaza FROM catalogo_vendedores"):
        plaza_por_vendedor[normalizar(r["vendedor"])] = r["plaza"]

    bookings_por_cliente = set()
    ultimo_booking_por_cliente = {}
    for r in db.execute(
        "SELECT cliente_servicio, max(fecha) AS ultima FROM reporte_bookings "
        "WHERE cliente_servicio IS NOT NULL GROUP BY cliente_servicio"
    ):
        clave = normalizar(r["cliente_servicio"])
        bookings_por_cliente.add(clave)
        actual = ultimo_booking_por_cliente.get(clave)
        if actual is None or r["ultima"] > actual:
            ultimo_booking_por_cliente[clave] = r["ultima"]

    clientes_con_cotizacion = set()
    ultima_cotizacion_por_cliente = {}
    for r in db.execute(
        "SELECT cliente_folio, max(fecha_creacion) AS ultima FROM crm_cotizaciones "
        "WHERE cliente_folio IS NOT NULL GROUP BY cliente_folio"
    ):
        clientes_con_cotizacion.add(r["cliente_folio"])
        ultima_cotizacion_por_cliente[r["cliente_folio"]] = r["ultima"]

    filas_clientes = db.execute(
        "SELECT folio, razon_social, vendedor, desarrollador "
        "FROM asignacion_de_clientes WHERE vendedor IS NOT NULL ORDER BY razon_social"
    ).fetchall()
    db.close()

    vendedor_forzado_norm = normalizar(vendedor_forzado) if vendedor_forzado else None
    vendedores_permitidos_norm = {normalizar(v) for v in vendedores_permitidos} if vendedores_permitidos is not None else None
    filas = []
    for r in filas_clientes:
        vkey = normalizar(r["vendedor"])
        plaza = plaza_por_vendedor.get(vkey, "#N/D")
        if plazas_permitidas is not None and plaza not in plazas_permitidas:
            continue
        if vendedor_forzado_norm is not None and vkey != vendedor_forzado_norm:
            continue
        if vendedores_permitidos_norm is not None and vkey not in vendedores_permitidos_norm:
            continue
        if vendedores_permitidos_norm is not None and vkey not in vendedores_permitidos_norm:
            continue
        if desarrollador_forzado is not None and not coincide_desarrollador(desarrollador_forzado, r["desarrollador"]):
            continue
        if desarrolladores_permitidos is not None and not any(
            coincide_desarrollador(d, r["desarrollador"]) for d in desarrolladores_permitidos
        ):
            continue
        filas.append({
            "folio": r["folio"],
            "cliente": r["razon_social"],
            "vendedor": r["vendedor"] or "#N/D",
            "desarrollador": r["desarrollador"] or "Sin asignar",
            "tiene_booking": normalizar(r["razon_social"]) in bookings_por_cliente,
            "tiene_cotizacion": r["folio"] in clientes_con_cotizacion,
            "ultima_actividad": formatear_ultima_actividad(
                ultimo_booking_por_cliente.get(normalizar(r["razon_social"])),
                ultima_cotizacion_por_cliente.get(r["folio"]),
            ),
        })
    return filas


def construir_cotizaciones_resumen_crm(cliente_folio=None, contacto_id=None):
    """Cotizaciones ligadas a un cliente (por cliente_folio) o a un contacto
    (por contacto_id), para los paneles 'Cotizaciones' de sus páginas de
    detalle. Trae el gran total (suma de líneas + su impuesto, por moneda)
    de cada una."""
    if cliente_folio is None and contacto_id is None:
        return []
    db = get_db()
    if cliente_folio is not None:
        filas = db.execute("""
            SELECT id, id_cotizacion, nombre_cotizacion, fecha_creacion
            FROM crm_cotizaciones WHERE cliente_folio = %s
            ORDER BY fecha_creacion DESC
        """, (cliente_folio,)).fetchall()
    else:
        filas = db.execute("""
            SELECT id, id_cotizacion, nombre_cotizacion, fecha_creacion
            FROM crm_cotizaciones WHERE contacto_id = %s
            ORDER BY fecha_creacion DESC
        """, (contacto_id,)).fetchall()

    resultado = []
    for f in filas:
        totales = db.execute("""
            SELECT moneda, SUM(cantidad * precio_unitario) AS subtotal, SUM(cantidad * precio_unitario * impuesto / 100.0) AS impuesto
            FROM crm_cotizacion_productos WHERE cotizacion_id = %s GROUP BY moneda
        """, (f["id"],)).fetchall()
        gran_total_texto = " / ".join(
            f"{t['moneda']} ${float(t['subtotal']) + float(t['impuesto'] or 0):,.2f}" for t in totales
        )
        resultado.append({
            "id": f["id"],
            "id_cotizacion": f["id_cotizacion"],
            "nombre_cotizacion": f["nombre_cotizacion"] or "",
            "fecha_creacion": f["fecha_creacion"].strftime("%Y-%m-%d") if f["fecha_creacion"] else "",
            "gran_total_texto": gran_total_texto,
        })
    db.close()
    return resultado


def construir_cliente_detalle_crm(folio, plazas_permitidas=None, vendedor_forzado=None, desarrollador_forzado=None,
                                   vendedores_permitidos=None, desarrolladores_permitidos=None):
    """Info de un cliente (asignacion_de_clientes) + sus bookings reales
    (reporte_bookings, casados por nombre de cliente) para la página de
    detalle de CRM → Clientes. Regresa None si el folio no existe o si el
    usuario no tiene permiso de ver la plaza de ese cliente."""
    db = get_db()
    plaza_por_vendedor = {}
    for r in db.execute("SELECT vendedor, plaza FROM catalogo_vendedores"):
        plaza_por_vendedor[normalizar(r["vendedor"])] = r["plaza"]

    cliente = db.execute(
        "SELECT folio, razon_social, vendedor, desarrollador, tipo_cliente, cant_booking, fecha_ultimo_booking "
        "FROM asignacion_de_clientes WHERE folio = %s",
        (folio,),
    ).fetchone()
    if cliente is None:
        db.close()
        return None

    plaza = plaza_por_vendedor.get(normalizar(cliente["vendedor"]), "#N/D")
    if plazas_permitidas is not None and plaza not in plazas_permitidas:
        db.close()
        return None
    if vendedor_forzado and normalizar(cliente["vendedor"]) != normalizar(vendedor_forzado):
        db.close()
        return None
    if vendedores_permitidos is not None and normalizar(cliente["vendedor"]) not in {normalizar(v) for v in vendedores_permitidos}:
        db.close()
        return None
    if desarrollador_forzado and not coincide_desarrollador(desarrollador_forzado, cliente["desarrollador"]):
        db.close()
        return None
    if desarrolladores_permitidos is not None and not any(
        coincide_desarrollador(d, cliente["desarrollador"]) for d in desarrolladores_permitidos
    ):
        db.close()
        return None

    bookings_cliente = db.execute(
        "SELECT referencia, fecha, venta, profit "
        "FROM reporte_bookings WHERE cliente_servicio ILIKE %s ORDER BY fecha DESC",
        (cliente["razon_social"],),
    ).fetchall()
    db.close()

    bookings = [{
        "referencia": b["referencia"] or "#N/D",
        "fecha": b["fecha"].astimezone(TZ_LOCAL).strftime("%Y-%m-%d") if b["fecha"] else "",
        "venta": round(float(b["venta"]), 2),
        "profit": round(float(b["profit"]), 2),
    } for b in bookings_cliente]

    return {
        "folio": cliente["folio"],
        "razon_social": cliente["razon_social"],
        "vendedor": cliente["vendedor"] or "#N/D",
        "desarrollador": cliente["desarrollador"] or "Sin asignar",
        "plaza": plaza,
        "tipo_cliente": cliente["tipo_cliente"] or "Sin clasificar",
        "cant_booking": cliente["cant_booking"] or 0,
        "fecha_ultimo_booking": cliente["fecha_ultimo_booking"].strftime("%Y-%m-%d") if cliente["fecha_ultimo_booking"] else "",
        "bookings": bookings,
    }


def construir_contactos_crm(plazas_permitidas=None, vendedor_forzado=None, desarrollador_forzado=None,
                             vendedores_permitidos=None, desarrolladores_permitidos=None):
    """Contactos del CRM con sus clientes y grupos asociados (muchos-a-muchos).
    Un contacto solo es visible si al menos uno de sus clientes asociados cae
    en una plaza permitida para el usuario; uno sin ningún cliente asociado
    no es visible para nadie con restricción de plaza/vendedor (solo se ve
    completo si no hay ninguna restricción). También trae si el contacto
    tiene cotizaciones reales (crm_cotizaciones, por contacto_id)."""
    db = get_db()
    plaza_por_vendedor = {}
    for r in db.execute("SELECT vendedor, plaza FROM catalogo_vendedores"):
        plaza_por_vendedor[normalizar(r["vendedor"])] = r["plaza"]

    clientes_con_booking = set()
    for r in db.execute(
        "SELECT DISTINCT cliente_servicio FROM reporte_bookings WHERE cliente_servicio IS NOT NULL"
    ):
        clientes_con_booking.add(normalizar(r["cliente_servicio"]))

    contactos_con_cotizacion = set()
    for r in db.execute(
        "SELECT DISTINCT contacto_id FROM crm_cotizaciones WHERE contacto_id IS NOT NULL"
    ):
        contactos_con_cotizacion.add(r["contacto_id"])

    filas = db.execute("""
        SELECT c.id, c.nombre, c.apellido, c.telefono, c.correo, c.observaciones, c.clientes_libres,
               COALESCE(array_agg(DISTINCT ac.razon_social) FILTER (WHERE ac.razon_social IS NOT NULL), '{}') AS clientes,
               COALESCE(array_agg(DISTINCT ac.vendedor) FILTER (WHERE ac.vendedor IS NOT NULL), '{}') AS vendedores,
               COALESCE(array_agg(DISTINCT ac.desarrollador) FILTER (WHERE ac.desarrollador IS NOT NULL), '{}') AS desarrolladores,
               COALESCE(array_agg(DISTINCT g.nombre) FILTER (WHERE g.nombre IS NOT NULL), '{}') AS grupos
        FROM crm_contactos c
        LEFT JOIN crm_contacto_clientes cc ON cc.contacto_id = c.id
        LEFT JOIN asignacion_de_clientes ac ON ac.folio = cc.cliente_folio
        LEFT JOIN crm_contacto_grupos cg ON cg.contacto_id = c.id
        LEFT JOIN crm_grupos g ON g.id = cg.grupo_id
        GROUP BY c.id
        ORDER BY c.nombre, c.apellido
    """).fetchall()
    db.close()

    vendedor_forzado_norm = normalizar(vendedor_forzado) if vendedor_forzado else None
    resultado = []
    for r in filas:
        vendedores_contacto = {normalizar(v) for v in r["vendedores"]}
        plazas_contacto = {plaza_por_vendedor.get(v, "#N/D") for v in vendedores_contacto}
        if plazas_permitidas is not None and not (plazas_contacto & plazas_permitidas):
            continue
        if vendedor_forzado_norm is not None and vendedor_forzado_norm not in vendedores_contacto:
            continue
        if vendedores_permitidos is not None and not (vendedores_contacto & {normalizar(v) for v in vendedores_permitidos}):
            continue
        if desarrollador_forzado is not None:
            desarrolladores_contacto = r["desarrolladores"]
            if desarrolladores_contacto and not any(coincide_desarrollador(desarrollador_forzado, d) for d in desarrolladores_contacto):
                continue
        if desarrolladores_permitidos is not None:
            desarrolladores_contacto = r["desarrolladores"]
            if desarrolladores_contacto and not any(
                coincide_desarrollador(d, dc) for d in desarrolladores_permitidos for dc in desarrolladores_contacto
            ):
                continue
        tiene_booking = any(normalizar(cl) in clientes_con_booking for cl in r["clientes"])
        resultado.append({
            "id": r["id"],
            "nombre": r["nombre"],
            "apellido": r["apellido"] or "",
            "telefono": r["telefono"] or "",
            "correo": r["correo"] or "",
            "observaciones": r["observaciones"] or "",
            "clientes": sorted(r["clientes"]),
            "clientes_libres": sorted(json.loads(r["clientes_libres"] or "[]")),
            "grupos": sorted(r["grupos"]),
            "tiene_booking": tiene_booking,
            "tiene_cotizacion": r["id"] in contactos_con_cotizacion,
        })
    return resultado


def sincronizar_contactos_grupo(db, grupo_id):
    """Reconstruye crm_contacto_grupos para este grupo a partir de los
    clientes que tiene asociados ahora mismo (crm_grupos_clientes) y los
    contactos de esos clientes (crm_contacto_clientes): cualquier contacto
    de un cliente del grupo queda automáticamente en el grupo, y se quita si
    su cliente sale — no requiere asociarlos a mano."""
    db.execute("DELETE FROM crm_contacto_grupos WHERE grupo_id = %s", (grupo_id,))
    db.execute("""
        INSERT INTO crm_contacto_grupos (contacto_id, grupo_id)
        SELECT DISTINCT cc.contacto_id, %s
        FROM crm_contacto_clientes cc
        JOIN crm_grupos_clientes gc ON gc.cliente_folio = cc.cliente_folio AND gc.grupo_id = %s
    """, (grupo_id, grupo_id))


def construir_grupos_crm(plazas_permitidas=None, vendedor_forzado=None, desarrollador_forzado=None,
                          vendedores_permitidos=None, desarrolladores_permitidos=None):
    """Grupos de clientes (crm_grupos) con cuántos clientes y contactos
    tiene cada uno. Un grupo es visible si al menos uno de sus clientes cae
    en una plaza permitida (mismo criterio que Clientes/Contactos)."""
    db = get_db()
    plaza_por_vendedor = {}
    for r in db.execute("SELECT vendedor, plaza FROM catalogo_vendedores"):
        plaza_por_vendedor[normalizar(r["vendedor"])] = r["plaza"]

    grupos = db.execute("SELECT id, nombre, creado_en FROM crm_grupos ORDER BY creado_en DESC").fetchall()
    miembros = db.execute("""
        SELECT gc.grupo_id, ac.vendedor, ac.desarrollador
        FROM crm_grupos_clientes gc
        JOIN asignacion_de_clientes ac ON ac.folio = gc.cliente_folio
    """).fetchall()
    contactos_por_grupo = {
        r["grupo_id"]: r["n"]
        for r in db.execute("SELECT grupo_id, count(*) AS n FROM crm_contacto_grupos GROUP BY grupo_id")
    }
    db.close()

    vendedor_forzado_norm = normalizar(vendedor_forzado) if vendedor_forzado else None
    desarrollador_forzado_norm = normalizar(desarrollador_forzado) if desarrollador_forzado else None
    vendedores_permitidos_norm = {normalizar(v) for v in vendedores_permitidos} if vendedores_permitidos is not None else None
    clientes_visibles_por_grupo = {}
    for m in miembros:
        vkey = normalizar(m["vendedor"])
        plaza = plaza_por_vendedor.get(vkey, "#N/D")
        if plazas_permitidas is not None and plaza not in plazas_permitidas:
            continue
        if vendedor_forzado_norm is not None and vkey != vendedor_forzado_norm:
            continue
        if vendedores_permitidos_norm is not None and vkey not in vendedores_permitidos_norm:
            continue
        if vendedores_permitidos_norm is not None and vkey not in vendedores_permitidos_norm:
            continue
        if desarrollador_forzado is not None and not coincide_desarrollador(desarrollador_forzado, m["desarrollador"]):
            continue
        if desarrolladores_permitidos is not None and not any(
            coincide_desarrollador(d, m["desarrollador"]) for d in desarrolladores_permitidos
        ):
            continue
        clientes_visibles_por_grupo[m["grupo_id"]] = clientes_visibles_por_grupo.get(m["grupo_id"], 0) + 1

    resultado = []
    for g in grupos:
        n_clientes = clientes_visibles_por_grupo.get(g["id"], 0)
        sin_restriccion = (
            plazas_permitidas is None and vendedor_forzado_norm is None and desarrollador_forzado_norm is None
            and vendedores_permitidos is None and desarrolladores_permitidos is None
        )
        if not sin_restriccion and n_clientes == 0:
            continue
        resultado.append({
            "id": g["id"], "nombre": g["nombre"], "creado_en": g["creado_en"],
            "clientes_n": n_clientes, "contactos_n": contactos_por_grupo.get(g["id"], 0),
        })
    return resultado


def construir_grupo_detalle_crm(grupo_id, plazas_permitidas=None, vendedor_forzado=None, desarrollador_forzado=None,
                                 vendedores_permitidos=None, desarrolladores_permitidos=None):
    """Un grupo con sus clientes miembro y los contactos que se le asociaron
    automáticamente (vía sincronizar_contactos_grupo)."""
    db = get_db()
    grupo = db.execute("SELECT id, nombre, creado_en FROM crm_grupos WHERE id = %s", (grupo_id,)).fetchone()
    if grupo is None:
        db.close()
        return None

    plaza_por_vendedor = {}
    for r in db.execute("SELECT vendedor, plaza FROM catalogo_vendedores"):
        plaza_por_vendedor[normalizar(r["vendedor"])] = r["plaza"]

    miembros_raw = db.execute("""
        SELECT ac.folio, ac.razon_social, ac.vendedor, ac.desarrollador
        FROM crm_grupos_clientes gc
        JOIN asignacion_de_clientes ac ON ac.folio = gc.cliente_folio
        WHERE gc.grupo_id = %s
        ORDER BY ac.razon_social
    """, (grupo_id,)).fetchall()

    contactos = db.execute("""
        SELECT DISTINCT c.id, c.nombre, c.apellido, c.correo, c.telefono
        FROM crm_contacto_grupos cg
        JOIN crm_contactos c ON c.id = cg.contacto_id
        WHERE cg.grupo_id = %s
        ORDER BY c.nombre, c.apellido
    """, (grupo_id,)).fetchall()
    db.close()

    vendedor_forzado_norm = normalizar(vendedor_forzado) if vendedor_forzado else None
    vendedores_permitidos_norm = {normalizar(v) for v in vendedores_permitidos} if vendedores_permitidos is not None else None
    miembros = []
    for m in miembros_raw:
        vkey = normalizar(m["vendedor"])
        plaza = plaza_por_vendedor.get(vkey, "#N/D")
        if plazas_permitidas is not None and plaza not in plazas_permitidas:
            continue
        if vendedor_forzado_norm is not None and vkey != vendedor_forzado_norm:
            continue
        if vendedores_permitidos_norm is not None and vkey not in vendedores_permitidos_norm:
            continue
        if vendedores_permitidos_norm is not None and vkey not in vendedores_permitidos_norm:
            continue
        if desarrollador_forzado is not None and not coincide_desarrollador(desarrollador_forzado, m["desarrollador"]):
            continue
        if desarrolladores_permitidos is not None and not any(
            coincide_desarrollador(d, m["desarrollador"]) for d in desarrolladores_permitidos
        ):
            continue
        miembros.append({"folio": m["folio"], "cliente": m["razon_social"], "vendedor": m["vendedor"] or "#N/D"})

    return {
        "id": grupo["id"], "nombre": grupo["nombre"], "creado_en": grupo["creado_en"],
        "miembros": miembros,
        "contactos": [
            {
                "id": c["id"],
                "nombre": f"{c['nombre']} {c['apellido'] or ''}".strip(),
                "correo": c["correo"] or "",
                "telefono": c["telefono"] or "",
            }
            for c in contactos
        ],
    }


def construir_contacto_detalle_crm(contacto_id, plazas_permitidas=None, vendedor_forzado=None, desarrollador_forzado=None,
                                    vendedores_permitidos=None, desarrolladores_permitidos=None):
    """Info de un contacto + sus clientes/grupos asociados + los bookings
    reales de esos clientes (reporte_bookings, casados por nombre), para la
    página de detalle de CRM → Contactos."""
    db = get_db()
    contacto = db.execute("SELECT * FROM crm_contactos WHERE id = %s", (contacto_id,)).fetchone()
    if contacto is None:
        db.close()
        return None

    plaza_por_vendedor = {}
    for r in db.execute("SELECT vendedor, plaza FROM catalogo_vendedores"):
        plaza_por_vendedor[normalizar(r["vendedor"])] = r["plaza"]

    clientes = db.execute("""
        SELECT ac.folio, ac.razon_social, ac.vendedor, ac.desarrollador
        FROM crm_contacto_clientes cc
        JOIN asignacion_de_clientes ac ON ac.folio = cc.cliente_folio
        WHERE cc.contacto_id = %s
        ORDER BY ac.razon_social
    """, (contacto_id,)).fetchall()

    plazas_contacto = {plaza_por_vendedor.get(normalizar(c["vendedor"]), "#N/D") for c in clientes}
    if plazas_permitidas is not None and not (plazas_contacto & plazas_permitidas):
        db.close()
        return None
    vendedores_contacto = {normalizar(c["vendedor"]) for c in clientes}
    if vendedor_forzado and normalizar(vendedor_forzado) not in vendedores_contacto:
        db.close()
        return None
    if vendedores_permitidos is not None and not (vendedores_contacto & {normalizar(v) for v in vendedores_permitidos}):
        db.close()
        return None
    if desarrollador_forzado:
        desarrolladores_contacto = [c["desarrollador"] for c in clientes if c["desarrollador"]]
        if desarrolladores_contacto and not any(coincide_desarrollador(desarrollador_forzado, d) for d in desarrolladores_contacto):
            db.close()
            return None
    if desarrolladores_permitidos is not None:
        desarrolladores_contacto = [c["desarrollador"] for c in clientes if c["desarrollador"]]
        if desarrolladores_contacto and not any(
            coincide_desarrollador(d, dc) for d in desarrolladores_permitidos for dc in desarrolladores_contacto
        ):
            db.close()
            return None

    grupos = db.execute("""
        SELECT g.nombre FROM crm_contacto_grupos cg
        JOIN crm_grupos g ON g.id = cg.grupo_id
        WHERE cg.contacto_id = %s ORDER BY g.nombre
    """, (contacto_id,)).fetchall()

    bookings = []
    if clientes:
        nombres_lower = [c["razon_social"].lower() for c in clientes]
        filas_bookings = db.execute(
            "SELECT referencia, fecha, cliente_servicio, venta "
            "FROM reporte_bookings WHERE lower(cliente_servicio) = ANY(%s) ORDER BY fecha DESC",
            (nombres_lower,),
        ).fetchall()
        bookings = [{
            "referencia": b["referencia"] or "#N/D",
            "fecha": b["fecha"].astimezone(TZ_LOCAL).strftime("%Y-%m-%d") if b["fecha"] else "",
            "cliente": b["cliente_servicio"],
            "venta": round(float(b["venta"]), 2),
        } for b in filas_bookings]
    db.close()

    return {
        "id": contacto["id"],
        "nombre": contacto["nombre"],
        "apellido": contacto["apellido"] or "",
        "telefono": contacto["telefono"] or "",
        "correo": contacto["correo"] or "",
        "observaciones": contacto["observaciones"] or "",
        "clientes": [c["razon_social"] for c in clientes],
        "clientes_libres": json.loads(contacto["clientes_libres"] or "[]"),
        "grupos": [g["nombre"] for g in grupos],
        "bookings": bookings,
    }


def opciones_clientes_grupos_crm(plazas_permitidas=None, vendedor_forzado=None, desarrollador_forzado=None,
                                  vendedores_permitidos=None, desarrolladores_permitidos=None):
    """Clientes y grupos que puede asociar el usuario en sesión a un
    contacto (crm_contacto_form.html): mismo criterio de plaza y "solo su
    información" que construir_clientes_crm/construir_grupos_crm — antes
    no filtraba nada y cualquiera veía el catálogo completo de clientes y
    grupos, sin importar su plaza o vendedor asociado."""
    db = get_db()
    plaza_por_vendedor = {
        normalizar(r["vendedor"]): r["plaza"] for r in db.execute("SELECT vendedor, plaza FROM catalogo_vendedores")
    }
    clientes_raw = db.execute(
        "SELECT folio, razon_social, vendedor, desarrollador FROM asignacion_de_clientes WHERE folio IS NOT NULL ORDER BY razon_social"
    ).fetchall()
    grupos_raw = db.execute("SELECT id, nombre FROM crm_grupos ORDER BY nombre").fetchall()
    miembros_grupo = db.execute("""
        SELECT gc.grupo_id, ac.vendedor, ac.desarrollador
        FROM crm_grupos_clientes gc
        JOIN asignacion_de_clientes ac ON ac.folio = gc.cliente_folio
    """).fetchall()
    db.close()

    vendedor_forzado_norm = normalizar(vendedor_forzado) if vendedor_forzado else None
    desarrollador_forzado_norm = normalizar(desarrollador_forzado) if desarrollador_forzado else None
    vendedores_permitidos_norm = {normalizar(v) for v in vendedores_permitidos} if vendedores_permitidos is not None else None

    def permitido(vendedor, desarrollador=None):
        vkey = normalizar(vendedor)
        plaza = plaza_por_vendedor.get(vkey, "#N/D")
        if plazas_permitidas is not None and plaza not in plazas_permitidas:
            return False
        if vendedor_forzado_norm is not None and vkey != vendedor_forzado_norm:
            return False
        if vendedores_permitidos_norm is not None and vkey not in vendedores_permitidos_norm:
            return False
        if desarrollador_forzado is not None and not coincide_desarrollador(desarrollador_forzado, desarrollador):
            return False
        if desarrolladores_permitidos is not None and not any(
            coincide_desarrollador(d, desarrollador) for d in desarrolladores_permitidos
        ):
            return False
        return True

    clientes = [r for r in clientes_raw if permitido(r["vendedor"], r["desarrollador"])]

    clientes_visibles_por_grupo = {}
    for m in miembros_grupo:
        if not permitido(m["vendedor"], m["desarrollador"]):
            continue
        clientes_visibles_por_grupo[m["grupo_id"]] = clientes_visibles_por_grupo.get(m["grupo_id"], 0) + 1
    sin_restriccion = (
        plazas_permitidas is None and vendedor_forzado_norm is None and desarrollador_forzado_norm is None
        and vendedores_permitidos is None and desarrolladores_permitidos is None
    )
    grupos = [g for g in grupos_raw if sin_restriccion or clientes_visibles_por_grupo.get(g["id"], 0) > 0]

    return clientes, grupos


def guardar_contacto_crm(contacto_id):
    """Crea o actualiza un contacto y reemplaza sus asociaciones de clientes
    y grupos por las que vengan en el formulario. Regresa None si guardó
    bien, o un mensaje de error si faltó el nombre."""
    # Los contactos se capturan siempre en mayúsculas (salvo teléfono y
    # correo, que no siguen esa convención).
    nombre = request.form.get("nombre", "").strip().upper()
    apellido = request.form.get("apellido", "").strip().upper()
    telefono = request.form.get("telefono", "").strip()
    correo = request.form.get("correo", "").strip()
    observaciones = request.form.get("observaciones", "").strip().upper()
    grupo_nuevo = request.form.get("grupo_nuevo", "").strip().upper()
    clientes_folios = {int(v) for v in request.form.getlist("clientes") if v.strip().lstrip("-").isdigit()}
    grupos_ids = {int(v) for v in request.form.getlist("grupos") if v.strip().isdigit()}
    # Clientes que el usuario escribió libremente porque no los encontró en
    # el catálogo (filtrado por su plaza/"solo su información") — no son
    # folios reales, solo el nombre tal cual lo capturó.
    clientes_libres = [
        v.strip().upper()[:120] for v in request.form.getlist("cliente_libre[]") if v.strip()
    ]

    if not nombre:
        return "El nombre es obligatorio."

    db = get_db()
    if grupo_nuevo:
        fila_grupo = db.execute(
            "INSERT INTO crm_grupos (nombre) VALUES (%s) "
            "ON CONFLICT (nombre) DO UPDATE SET nombre = EXCLUDED.nombre RETURNING id",
            (grupo_nuevo,),
        ).fetchone()
        grupos_ids.add(fila_grupo["id"])

    if contacto_id is None:
        fila = db.execute(
            "INSERT INTO crm_contactos (nombre, apellido, telefono, correo, observaciones, clientes_libres) "
            "VALUES (%s, %s, %s, %s, %s, %s) RETURNING id",
            (nombre, apellido, telefono, correo, observaciones, json.dumps(clientes_libres)),
        ).fetchone()
        contacto_id = fila["id"]
    else:
        # Si el usuario está restringido por plaza o "solo su información",
        # el formulario solo le mostró (y le dejó tocar) los clientes/
        # grupos dentro de su alcance — sin esto, guardar borraría de un
        # plumazo cualquier asociación fuera de su alcance que el contacto
        # ya tuviera, aunque el usuario nunca haya podido verla ni tocarla.
        plazas_permitidas = plazas_permitidas_usuario()
        vendedor_forzado = vendedor_forzado_usuario()
        desarrollador_forzado = desarrollador_forzado_usuario()
        vendedores_permitidos = vendedores_permitidos_usuario()
        desarrolladores_permitidos = desarrolladores_permitidos_usuario()
        if (
            plazas_permitidas is not None or vendedor_forzado or desarrollador_forzado
            or vendedores_permitidos is not None or desarrolladores_permitidos is not None
        ):
            clientes_visibles, grupos_visibles = opciones_clientes_grupos_crm(
                plazas_permitidas, vendedor_forzado, desarrollador_forzado,
                vendedores_permitidos, desarrolladores_permitidos,
            )
            folios_visibles = {c["folio"] for c in clientes_visibles}
            grupos_visibles_ids = {g["id"] for g in grupos_visibles}
            clientes_actuales = {
                r["cliente_folio"] for r in db.execute(
                    "SELECT cliente_folio FROM crm_contacto_clientes WHERE contacto_id = %s", (contacto_id,)
                )
            }
            grupos_actuales = {
                r["grupo_id"] for r in db.execute(
                    "SELECT grupo_id FROM crm_contacto_grupos WHERE contacto_id = %s", (contacto_id,)
                )
            }
            clientes_folios |= (clientes_actuales - folios_visibles)
            grupos_ids |= (grupos_actuales - grupos_visibles_ids)

        db.execute(
            "UPDATE crm_contactos SET nombre = %s, apellido = %s, telefono = %s, correo = %s, observaciones = %s, "
            "clientes_libres = %s WHERE id = %s",
            (nombre, apellido, telefono, correo, observaciones, json.dumps(clientes_libres), contacto_id),
        )
        db.execute("DELETE FROM crm_contacto_clientes WHERE contacto_id = %s", (contacto_id,))
        db.execute("DELETE FROM crm_contacto_grupos WHERE contacto_id = %s", (contacto_id,))

    for folio in clientes_folios:
        db.execute(
            "INSERT INTO crm_contacto_clientes (contacto_id, cliente_folio) VALUES (%s, %s) ON CONFLICT DO NOTHING",
            (contacto_id, folio),
        )
    for grupo_id in grupos_ids:
        db.execute(
            "INSERT INTO crm_contacto_grupos (contacto_id, grupo_id) VALUES (%s, %s) ON CONFLICT DO NOTHING",
            (contacto_id, grupo_id),
        )
    db.commit()
    db.close()
    g._contacto_guardado_id = contacto_id
    return None


VENCIMIENTO_DIAS = ("15", "30", "45", "60")


def generar_id_cotizacion(db):
    """ID de 12 caracteres con prefijo 'COT-' (COT- + 8 dígitos), único en
    crm_cotizaciones (reintenta si choca)."""
    for _ in range(20):
        candidato = f"COT-{random.randint(0, 99999999):08d}"
        if not db.execute("SELECT 1 FROM crm_cotizaciones WHERE id_cotizacion = %s", (candidato,)).fetchone():
            return candidato
    raise RuntimeError("No se pudo generar un ID de cotización único.")


def generar_referencia_solicitud_maritimo(db):
    """Referencia secuencial 'COT-5000', 'COT-5001', ... para
    crm_solicitudes_maritimo_aereo (arranca en 5000)."""
    fila = db.execute(
        "SELECT referencia FROM crm_solicitudes_maritimo_aereo ORDER BY id DESC LIMIT 1"
    ).fetchone()
    siguiente = int(fila["referencia"].split("-")[-1]) + 1 if fila and fila["referencia"] else 5000
    return f"COT-{siguiente}"


def generar_referencia_solicitud_transporte_terrestre(db):
    """Referencia secuencial 'COTTI-5000', 'COTTI-5001', ... para
    crm_solicitudes_transporte_terrestre (arranca en 5000)."""
    fila = db.execute(
        "SELECT referencia FROM crm_solicitudes_transporte_terrestre ORDER BY id DESC LIMIT 1"
    ).fetchone()
    siguiente = int(fila["referencia"].split("-")[-1]) + 1 if fila and fila["referencia"] else 5000
    return f"COTTI-{siguiente}"


def generar_referencia_solicitud_transporte_nacional(db):
    """Referencia 'TN-xxxxx' con 5 dígitos aleatorios (no secuencial, a
    diferencia de Marítimo/Terrestre Internacional) para
    crm_solicitudes_transporte_nacional — reintenta si el azar choca con
    una ya existente (el campo es unique)."""
    for _ in range(20):
        referencia = f"TN-{secrets.randbelow(100000):05d}"
        existe = db.execute(
            "SELECT 1 FROM crm_solicitudes_transporte_nacional WHERE referencia = %s", (referencia,)
        ).fetchone()
        if not existe:
            return referencia
    raise RuntimeError("No se pudo generar una referencia única para la solicitud de Transporte Nacional.")


def construir_cotizaciones_crm(
    plazas_permitidas=None, vendedor_forzado=None, creador_extra=None, desarrollador_forzado=None,
    solo_propias=False, usuario_id_actual=None, vendedores_permitidos=None, desarrolladores_permitidos=None,
):
    """Cotizaciones con su cliente (o prospecto) resuelto. Una cotización con
    cliente real hereda su restricción de plaza (igual que Clientes/Contactos);
    una de prospecto no tiene plaza que restringir, así que es visible para
    todos los que puedan ver el CRM. `creador_extra` es una excepción
    puntual (Catálogos → Visualización de Plazas, correo de auth.users):
    las cotizaciones CREADAS POR esa persona también cuentan como propias
    aquí, aunque en el resto del CRM sigan sin verse. `solo_propias` (con
    `usuario_id_actual`) es una restricción aparte: solo ve las que ÉL
    creó, sin importar plaza/vendedor/desarrollador — se combina con las
    demás (todas deben cumplirse)."""
    db = get_db()
    plaza_por_vendedor = {}
    for r in db.execute("SELECT vendedor, plaza FROM catalogo_vendedores"):
        plaza_por_vendedor[normalizar(r["vendedor"])] = r["plaza"]
    plaza_por_desarrollador = {
        normalizar(r["desarrollador"]): r["plaza"] for r in db.execute("SELECT desarrollador, plaza FROM catalogo_desarrolladores")
    }

    filas = db.execute("""
        SELECT co.id, co.id_cotizacion, co.nombre_cotizacion, co.fecha_creacion, co.fecha_vencimiento, co.vencimiento_modo,
               co.cliente_folio, co.cliente_prospecto, ac.razon_social AS cliente_nombre, ac.vendedor AS cliente_vendedor,
               ac.desarrollador AS cliente_desarrollador, co.creado_por_user_id,
               co.contacto_id, ct.nombre AS contacto_nombre, ct.apellido AS contacto_apellido,
               co.origen, co.destino, co.hazmat, co.hazmat_clase, co.hazmat_un_imo,
               i.nombre AS incoterm, m.nombre AS modalidad,
               co.estibable, co.tiempo_traslado, co.via, co.seguro_mercancia,
               co.profit_estimado, co.tipo_cambio, co.descripcion, co.estatus,
               f.nombre_firma, cu.email AS creador_correo, crp.vendedor_asociado AS creador_vendedor_asociado, crp.desarrollador_asociado AS creador_desarrollador_asociado,
               sp.hay_no_visto AS pricing_hay_no_visto, sp.hay_abierta AS pricing_hay_abierta,
               sp.total_solicitudes AS pricing_total_solicitudes
        FROM crm_cotizaciones co
        LEFT JOIN asignacion_de_clientes ac ON ac.folio = co.cliente_folio
        LEFT JOIN crm_contactos ct ON ct.id = co.contacto_id
        LEFT JOIN crm_incoterms i ON i.id = co.incoterm_id
        LEFT JOIN crm_modalidades m ON m.id = co.modalidad_id
        LEFT JOIN crm_firmas f ON f.user_id = co.creado_por_user_id
        LEFT JOIN auth.users cu ON cu.id = co.creado_por_user_id
        LEFT JOIN app_user_permissions crp ON crp.user_id = co.creado_por_user_id
        LEFT JOIN LATERAL (
            -- La solicitud de Pricing más reciente de la cotización, sin
            -- importar si es Marítimo/Aéreo o Transporte Terrestre
            -- Internacional — antes solo se veía la de Marítimo/Aéreo, así
            -- que una solicitud de Terrestre nunca prendía el indicador
            -- "Pricing" (New/Pendiente/Ok) en el listado de Cotizaciones.
            -- Todas las solicitudes de Pricing de la cotización (Marítimo/Aéreo,
            -- Terrestre Internacional y Nacional), no solo la más reciente:
            -- antes una solicitud nueva pendiente "tapaba" la respuesta de otra.
            SELECT
                bool_or(ultima_respuesta_en IS NOT NULL
                        AND (visto_por_vendedor_en IS NULL OR visto_por_vendedor_en < ultima_respuesta_en)) AS hay_no_visto,
                bool_or(estado_mas_reciente NOT IN ('Cotizado', 'Cotizada', 'Rechazada', 'Información Faltante', 'Información Pendiente')) AS hay_abierta,
                count(*) AS total_solicitudes
            FROM (
                SELECT s.estado AS estado_mas_reciente, s.visto_por_vendedor_en,
                       coalesce((SELECT max(creado_en) FROM crm_solicitudes_pricing_respuestas WHERE solicitud_id = s.id), s.respondido_en) AS ultima_respuesta_en
                FROM crm_solicitudes_maritimo_aereo s
                WHERE s.cotizacion_id = co.id
                UNION ALL
                SELECT s.estado, s.visto_por_vendedor_en,
                       coalesce((SELECT max(creado_en) FROM crm_solicitudes_transporte_terrestre_respuestas WHERE solicitud_id = s.id), s.respondido_en)
                FROM crm_solicitudes_transporte_terrestre s
                WHERE s.cotizacion_id = co.id
                UNION ALL
                SELECT s.estado, s.visto_por_vendedor_en,
                       coalesce((SELECT max(creado_en) FROM crm_solicitudes_transporte_nacional_respuestas WHERE solicitud_id = s.id), s.respondido_en)
                FROM crm_solicitudes_transporte_nacional s
                WHERE s.cotizacion_id = co.id
            ) combinado
        ) sp ON true
        ORDER BY co.fecha_creacion DESC, co.id DESC
    """).fetchall()

    totales_por_moneda = {}
    for r in db.execute("""
        SELECT cotizacion_id, moneda,
               SUM(cantidad * precio_unitario) AS subtotal,
               SUM(cantidad * precio_unitario * impuesto / 100.0) AS impuesto
        FROM crm_cotizacion_productos GROUP BY cotizacion_id, moneda
    """):
        totales_por_moneda.setdefault(r["cotizacion_id"], {})[r["moneda"]] = {
            "subtotal": float(r["subtotal"]),
            "impuesto": float(r["impuesto"] or 0),
            "total": float(r["subtotal"]) + float(r["impuesto"] or 0),
        }

    cotizaciones_con_booking = {
        r["cotizacion_id"] for r in db.execute("SELECT DISTINCT cotizacion_id FROM crm_cotizacion_bookings")
    }
    db.close()
    hoy = datetime.now(TZ_LOCAL).date()

    vendedor_forzado_norm = normalizar(vendedor_forzado) if vendedor_forzado else None
    desarrollador_forzado_norm = normalizar(desarrollador_forzado) if desarrollador_forzado else None
    vendedores_permitidos_norm = {normalizar(v) for v in vendedores_permitidos} if vendedores_permitidos is not None else None
    creador_extra_lower = creador_extra.lower() if creador_extra else None
    resultado = []
    for r in filas:
        es_creador_extra = bool(
            creador_extra_lower and r["creador_correo"] and r["creador_correo"].lower() == creador_extra_lower
        )
        # Lo que YO mismo creé siempre se ve, sin importar plaza/vendedor/
        # desarrollador — igual que ya pasaba con creador_extra (una
        # excepción configurada a mano para OTRA persona), pero automático
        # para cualquier usuario restringido: de otro modo alguien con
        # "solo ver sus cuentas"/"solo ver su información" podía crear una
        # cotización y luego no verla ni él mismo, si el cliente no calzaba
        # (todavía) con su plaza/vendedor/desarrollador asignado.
        es_creacion_propia = bool(usuario_id_actual and str(r["creado_por_user_id"] or "") == str(usuario_id_actual))
        es_prospecto = r["cliente_folio"] is None
        # "Solo ver las que crea": restricción aparte de plaza/vendedor/
        # desarrollador, comparando directamente el user_id del creador — se
        # aplica antes que nada, salvo la excepción de creador_extra (que ya
        # significa "trata esto como si lo hubiera creado yo").
        if solo_propias and not es_creador_extra and str(r["creado_por_user_id"] or "") != str(usuario_id_actual or ""):
            continue
        vendedor_texto = ""
        plaza = ""
        if not es_prospecto:
            vkey = normalizar(r["cliente_vendedor"])
            plaza = plaza_por_vendedor.get(vkey, "#N/D")
            if not (es_creador_extra or es_creacion_propia):
                if plazas_permitidas is not None and plaza not in plazas_permitidas:
                    continue
                if vendedor_forzado_norm is not None and vkey != vendedor_forzado_norm:
                    continue
                if vendedores_permitidos_norm is not None and vkey not in vendedores_permitidos_norm:
                    continue
                if desarrollador_forzado is not None and not coincide_desarrollador(desarrollador_forzado, r["cliente_desarrollador"]):
                    continue
                if desarrolladores_permitidos is not None and not any(
                    coincide_desarrollador(d, r["cliente_desarrollador"]) for d in desarrolladores_permitidos
                ):
                    continue
            cliente_texto = r["cliente_nombre"] or "#N/D"
            vendedor_texto = r["cliente_vendedor"] or "#N/D"
        else:
            cliente_texto = f"Prospecto: {r['cliente_prospecto']}" if r["cliente_prospecto"] else "Prospecto"
            # Un prospecto no tiene cliente de catálogo del que heredar
            # vendedor/plaza — pero si quien la creó es un desarrollador
            # (Catálogos → Desarrolladores), se le asigna la plaza que tiene
            # registrada ahí, en vez de quedar sin plaza ni vendedor. Se
            # prioriza el vendedor_asociado o el desarrollador_asociado de su
            # cuenta (el vínculo explícito Catálogos → Visualización de
            # Plazas — p.ej. una cuenta genérica de captura como "Account6"
            # asociada a "GRECIA AGUIRRE" para que sus cotizaciones cuenten
            # para ella) sobre el nombre derivado de firma/correo, que puede
            # traer apellido y no calzar con el catálogo (ver el bug ya
            # corregido en construir_inicio_crm para el mismo problema con
            # vendedores).
            identidad_creador = (
                r["creador_vendedor_asociado"] or r["creador_desarrollador_asociado"] or quitar_titulo(r["nombre_firma"]) or nombre_desde_correo(r["creador_correo"])
            )
            # Un usuario restringido a "solo ver su información" (vendedor) o
            # "solo ver sus cuentas" (desarrollador) solo debe ver los
            # prospectos que él mismo creó — si no, vería todos los
            # prospectos de la empresa sin importar su restricción (bug real:
            # el prospecto de un vendedor le aparecía a otro vendedor
            # restringido, ya que antes solo se filtraba por desarrollador).
            if not (es_creador_extra or es_creacion_propia):
                if vendedor_forzado_norm is not None and normalizar(identidad_creador) != vendedor_forzado_norm:
                    continue
                if vendedores_permitidos_norm is not None and normalizar(identidad_creador) not in vendedores_permitidos_norm:
                    continue
                if desarrollador_forzado_norm is not None and normalizar(identidad_creador) != desarrollador_forzado_norm:
                    continue
                if desarrolladores_permitidos is not None and normalizar(identidad_creador) not in {
                    normalizar(d) for d in desarrolladores_permitidos
                }:
                    continue
            # `identidad_creador` casi siempre es un VENDEDOR (el caso común:
            # cuenta de un vendedor asociada vía vendedor_asociado), pero el
            # código solo revisaba plaza_por_desarrollador — si no calzaba
            # ahí, vendedor_texto/plaza se quedaban en blanco por completo,
            # aunque la cuenta sí tuviera un vendedor_asociado válido (bug
            # real: fausto.mariscal@av2logistics.com con
            # vendedor_asociado="Omar Mariscal" no mostraba NINGÚN vendedor
            # en sus cotizaciones de prospecto, porque "Omar Mariscal" es un
            # vendedor, no un desarrollador). Ahora se revisan ambos
            # catálogos, igual que ya se hace para clientes reales.
            vendedor_texto = identidad_creador or "#N/D"
            plaza = (
                plaza_por_vendedor.get(normalizar(identidad_creador))
                or plaza_por_desarrollador.get(normalizar(identidad_creador))
                or "#N/D"
            )
            # Un usuario limitado por plaza (p.ej. Angélica Coronado, solo
            # Monterrey) tampoco debe ver prospectos de otras plazas: la plaza
            # del prospecto es la de quien lo creó. Antes los prospectos no se
            # filtraban por plaza y le aparecían los de toda la empresa.
            if plazas_permitidas is not None and plaza not in plazas_permitidas and not (es_creador_extra or es_creacion_propia):
                continue

        contacto_texto = f"{r['contacto_nombre']} {r['contacto_apellido'] or ''}".strip() if r["contacto_id"] else ""

        pricing_estado = (
            None if not r["pricing_total_solicitudes"]
            else "nuevo" if r["pricing_hay_no_visto"]
            else "pendiente" if r["pricing_hay_abierta"]
            else "respondida"
        )
        # Quién creó la cotización, con la misma identidad que usa CRM →
        # Inicio para contarla (vendedor/desarrollador asociado a la cuenta,
        # luego firma/correo) — para que el chip de Inicio filtre lo mismo.
        creador_identidad = (
            r["creador_vendedor_asociado"] or r["creador_desarrollador_asociado"]
            or quitar_titulo(r["nombre_firma"]) or nombre_desde_correo(r["creador_correo"]) or ""
        )
        resultado.append({
            "id": r["id"],
            "creador": creador_identidad,
            "pricing_estado": pricing_estado,
            "id_cotizacion": r["id_cotizacion"],
            "nombre_cotizacion": r["nombre_cotizacion"] or "",
            "cliente": cliente_texto,
            "es_prospecto": es_prospecto,
            "vendedor": vendedor_texto,
            "plaza": plaza,
            "contacto": contacto_texto,
            "fecha_creacion": r["fecha_creacion"].strftime("%Y-%m-%d") if r["fecha_creacion"] else "",
            "fecha_vencimiento": r["fecha_vencimiento"].strftime("%Y-%m-%d") if r["fecha_vencimiento"] else "",
            "origen": r["origen"] or "",
            "destino": r["destino"] or "",
            "hazmat": r["hazmat"],
            "hazmat_clase": r["hazmat_clase"] or "",
            "hazmat_un_imo": r["hazmat_un_imo"] or "",
            "incoterm": r["incoterm"] or "",
            "modalidad": r["modalidad"] or "",
            "estibable": r["estibable"],
            "tiempo_traslado": r["tiempo_traslado"] or "",
            "via": r["via"] or "",
            "seguro_mercancia": r["seguro_mercancia"],
            "profit_estimado": float(r["profit_estimado"]) if r["profit_estimado"] is not None else None,
            "tipo_cambio": float(r["tipo_cambio"]) if r["tipo_cambio"] is not None else None,
            "descripcion": r["descripcion"] or "",
            "estatus": calcular_estatus_cotizacion(r["estatus"], r["fecha_vencimiento"], r["id"] in cotizaciones_con_booking, hoy),
            "totales_moneda": totales_por_moneda.get(r["id"], {}),
            "gran_total_texto": " / ".join(
                f"{moneda} ${datos['total']:,.2f}"
                for moneda, datos in totales_por_moneda.get(r["id"], {}).items()
            ),
        })
    return resultado


TITULOS_RE = re.compile(r"^(LIC|ING|MTRO|MTRA|DR|DRA|C\.P|CP)\.?\s+", re.IGNORECASE)


def quitar_titulo(nombre):
    """'Lic. Marielbis Camacaro' -> 'Marielbis Camacaro', para poder cruzar
    el nombre de una firma con el nombre de vendedor del catálogo."""
    return TITULOS_RE.sub("", (nombre or "").strip())


ETIQUETA_PERIODO_ANTERIOR = {
    "hoy": "hace una semana", "semana": "la semana pasada", "mes": "el mes pasado", "personalizado": "el periodo anterior",
}

# Scorecard mensual por vendedor (CRM → Resultados). Los targets de Quotations
# y Activities son fijos para todos los vendedores (todavía no hay un
# catálogo para capturarlos distinto por persona); el de GP sí varía por
# vendedor porque sale del catálogo de Presupuesto.
SCORECARD_CATEGORIAS = [
    {
        "grupo": "GP", "etiqueta": "Gross Profit", "peso": 40, "campo_target": "presupuesto", "campo_logrado": "profit",
        "es_moneda": True,
        "nota_target": "Es el presupuesto capturado para este vendedor en el mes (Catálogos → Presupuesto).",
        "nota_logrado": "Profit de sus bookings del mes (Venta Mensual).",
    },
    {
        "grupo": "New Customer", "etiqueta": "New Customer", "peso": 20, "target_fijo": 2, "campo_logrado": "clientes_nuevos",
        "es_moneda": False,
        "nota_target": "Fijo: 2 clientes nuevos por vendedor al mes.",
        "nota_logrado": "Clientes nuevos del mes, calculados por el sistema (tarjeta Clientes nuevos de Inicio).",
    },
    {
        "grupo": "Quotations", "etiqueta": "Quotations", "peso": 10, "target_fijo": 40, "campo_logrado": "cotizaciones",
        "es_moneda": False,
        "nota_target": "Fijo: 40 cotizaciones por vendedor al mes.",
        "nota_logrado": "Cotizaciones registradas en el mes (crm_cotizaciones).",
    },
    {
        "grupo": "Activities", "etiqueta": "Customer Facing Visit", "peso": 10, "target_fijo": 10,
        "campo_logrado": "customer_facing_visit", "es_moneda": False,
        "nota_target": "Fijo: 10 visitas por vendedor al mes.",
        "nota_logrado": "Tareas de Customer Facing Visit del mes ya autorizadas por un Autorizador (CRM → Tareas).",
    },
    {
        "grupo": "Activities", "etiqueta": "Virtual Meeting", "peso": 20, "target_fijo": 20,
        "campo_logrado": "virtual_meeting", "es_moneda": False,
        "nota_target": "Fijo: 20 reuniones virtuales por vendedor al mes.",
        "nota_logrado": "Tareas de Virtual Meeting del mes ya autorizadas por un Autorizador (CRM → Tareas).",
    },
]


def construir_scorecard_vendedor(resumen):
    """Arma las filas del Scorecard (Target/Achieved/Ach%/Weight/Point) para
    un vendedor a partir de su `resumen_vendedor` del mes (ver
    construir_inicio_crm). `resumen` puede ser None (vendedor sin ninguna
    actividad ese mes) — en ese caso todo queda en 0/pendiente."""
    resumen = resumen or {}
    filas = []
    resultado = 0.0
    for cat in SCORECARD_CATEGORIAS:
        target = resumen.get(cat["campo_target"], 0.0) if "campo_target" in cat else cat["target_fijo"]
        target = float(target or 0)
        logrado = resumen.get(cat["campo_logrado"]) if cat["campo_logrado"] else None
        pendiente = cat["campo_logrado"] is None
        if pendiente or target <= 0:
            ach_pct = None
            point = 0.0
        else:
            ach_pct = (float(logrado or 0) / target) * 100
            point = ach_pct / 100 * cat["peso"]
        resultado += point
        filas.append({
            **cat, "target": target, "logrado": logrado, "ach_pct": ach_pct, "point": point,
            "sin_presupuesto": (not pendiente and target <= 0),
        })
    return {"filas": filas, "resultado": round(resultado, 1)}


def construir_scorecard_grupo(resumenes):
    """Arma el Scorecard agregado de un grupo de vendedores (una Plaza):
    Target, Achieved y Ach % son la SUMA de todos los vendedores del grupo
    (Ach % = Achieved total ÷ Target total), así que cuadran directo entre
    sí; un vendedor con un presupuesto mucho más grande pesa más en el
    resultado del grupo, igual que pesaría más en el negocio real.
    `resumenes` es una lista de resumen_vendedor (ver construir_inicio_crm);
    regresa None si viene vacía."""
    if not resumenes:
        return None
    scorecards = [(r["nombre"], construir_scorecard_vendedor(r)) for r in resumenes]

    filas = []
    for i, cat in enumerate(SCORECARD_CATEGORIAS):
        target_sum = sum(sc["filas"][i]["target"] for _, sc in scorecards)
        logrado_sum = sum((sc["filas"][i]["logrado"] or 0) for _, sc in scorecards)
        pendiente = cat["campo_logrado"] is None
        if pendiente or target_sum <= 0:
            ach_pct = None
            point = 0.0
        else:
            ach_pct = (logrado_sum / target_sum) * 100
            point = ach_pct / 100 * cat["peso"]
        filas.append({
            **cat, "target": target_sum, "logrado": logrado_sum, "ach_pct": ach_pct, "point": point,
            "sin_presupuesto": (not pendiente and target_sum <= 0),
        })
    resultado = round(sum(f["point"] for f in filas), 1)
    roster = sorted(
        [{"nombre": nombre, "resultado": sc["resultado"]} for nombre, sc in scorecards],
        key=lambda r: -r["resultado"],
    )
    return {"filas": filas, "resultado": resultado, "roster": roster, "n_vendedores": len(scorecards)}


def construir_tendencia_resultado(
    plaza_filtro, vendedor_filtro, mes_referencia, meses_atras, plazas_permitidas, creador_extra_cotizaciones=None,
    vendedores_permitidos=None, desarrolladores_permitidos=None,
):
    """Resultado del Scorecard (vendedor, grupo o compañía, según el mismo
    alcance que se esté viendo en Resultados) de los `meses_atras` meses
    más recientes, incluyendo `mes_referencia` — para graficar su
    tendencia. Cada llamada recalcula un mes completo con
    construir_inicio_crm, así que el costo crece con meses_atras; para
    esta pantalla (6 meses) es aceptable — una sola conexión compartida
    para las 6 llamadas (construir_inicio_crm acepta `db`), porque contra
    Supabase abrir la conexión pesa más que las consultas mismas."""
    anio_ref, mes_ref = (int(x) for x in mes_referencia.split("-"))
    db = get_db()
    puntos = []
    for i in range(meses_atras - 1, -1, -1):
        total = anio_ref * 12 + (mes_ref - 1) - i
        anio, mes = total // 12, total % 12 + 1
        fecha_inicio = date(anio, mes, 1)
        fecha_fin = date(anio, mes, calendar.monthrange(anio, mes)[1])
        datos_mes = construir_inicio_crm(
            "mes", fecha_inicio, fecha_fin, plaza_filtro, vendedor_filtro, plazas_permitidas, db=db,
            creador_extra_cotizaciones=creador_extra_cotizaciones,
            vendedores_permitidos=vendedores_permitidos, desarrolladores_permitidos=desarrolladores_permitidos,
        )
        if vendedor_filtro:
            resumen = datos_mes["resumen_vendedor"].get(normalizar(vendedor_filtro))
            sc = construir_scorecard_vendedor(resumen)
        else:
            if plaza_filtro:
                resumenes = [r for r in datos_mes["resumen_vendedor"].values() if r["plaza"] == plaza_filtro]
            else:
                resumenes = list(datos_mes["resumen_vendedor"].values())
            sc = construir_scorecard_grupo(resumenes)
        puntos.append({
            "mes": f"{anio}-{mes:02d}",
            "etiqueta": f"{MESES_ES[mes - 1][:3]} {str(anio)[2:]}",
            "resultado": sc["resultado"] if sc else None,
            # La fila 0 del Scorecard es siempre GP, y su "logrado" es
            # justo el profit del mes (del vendedor, grupo o compañía según
            # el mismo alcance) — se reaprovecha en vez de volver a sumarlo.
            "profit": sc["filas"][0]["logrado"] if sc else None,
        })
    db.close()
    return puntos


def construir_resultados_acumulado(
    meses_lista, plaza_filtro, vendedor_filtro, plazas_permitidas=None, creador_extra_cotizaciones=None,
    desarrollador_filtro=None, vendedores_permitidos=None, desarrolladores_permitidos=None,
):
    """Igual que construir_inicio_crm + construir_detalle_resultados_mes,
    pero sumando un conjunto arbitrario de meses (no necesariamente
    contiguos) elegidos a mano en Resultados — p.ej. Enero + Marzo, sin
    Febrero. No hay "periodo anterior" contra el cual comparar (no aplica
    para una selección libre), así que los KPIs no traen delta. Una sola
    conexión para todas las llamadas, igual que construir_tendencia_
    resultado — contra Supabase abrir la conexión pesa más que las
    consultas mismas."""
    meses_ordenados = sorted(meses_lista)
    db = get_db()

    kpis = {"cotizaciones": 0, "ganadas": 0, "perdidas": 0, "bookings": 0, "venta": 0.0, "profit": 0.0, "clientes_nuevos": 0, "customer_facing_visit": 0, "virtual_meeting": 0, "calls": 0,
            "ganadas_creadas_periodo": 0, "perdidas_creadas_periodo": 0}
    resumen_vendedor = {}
    ranking_desarrolladores_map = {}
    plazas_opciones = set()
    vendedores_opciones = set()
    desarrolladores_opciones = set()
    clientes_nuevos_detalle = []
    cotizaciones_por_estatus = {"vigente": [], "vencido": [], "ganada": [], "perdida": []}
    detalle_ultimo_mes = None
    campos_resumen_vendedor = (
        "bookings", "venta", "profit", "cotizaciones", "presupuesto",
        "clientes_nuevos", "customer_facing_visit", "virtual_meeting",
    )

    for mes in meses_ordenados:
        anio, mnum = (int(x) for x in mes.split("-"))
        fecha_inicio_mes = date(anio, mnum, 1)
        fecha_fin_mes = date(anio, mnum, calendar.monthrange(anio, mnum)[1])

        datos_mes = construir_inicio_crm(
            "mes", fecha_inicio_mes, fecha_fin_mes, plaza_filtro, vendedor_filtro, plazas_permitidas, db=db,
            creador_extra_cotizaciones=creador_extra_cotizaciones, desarrollador_filtro=desarrollador_filtro,
            vendedores_permitidos=vendedores_permitidos, desarrolladores_permitidos=desarrolladores_permitidos,
        )
        k = datos_mes["kpis"]
        for campo in ("cotizaciones", "ganadas", "perdidas", "bookings", "venta", "profit", "clientes_nuevos", "customer_facing_visit", "virtual_meeting", "calls",
                      "ganadas_creadas_periodo", "perdidas_creadas_periodo"):
            kpis[campo] += k.get(campo, 0)

        for key, fila in datos_mes["resumen_vendedor"].items():
            acc = resumen_vendedor.setdefault(key, {
                "nombre": fila["nombre"], "plaza": fila["plaza"],
                **{campo: (0.0 if campo in ("venta", "profit", "presupuesto") else 0) for campo in campos_resumen_vendedor},
            })
            for campo in campos_resumen_vendedor:
                acc[campo] += fila.get(campo, 0) or 0

        for fila in datos_mes["ranking_desarrolladores"]:
            key = normalizar(fila["nombre"])
            acc = ranking_desarrolladores_map.setdefault(key, {
                "nombre": fila["nombre"], "plaza": fila["plaza"], "bookings": 0, "venta": 0.0, "profit": 0.0, "cotizaciones": 0,
            })
            for campo in ("bookings", "venta", "profit", "cotizaciones"):
                acc[campo] += fila.get(campo, 0) or 0

        plazas_opciones.update(p for p in datos_mes["plazas_opciones"] if p)
        vendedores_opciones.update(datos_mes["vendedores_opciones"])
        desarrolladores_opciones.update(datos_mes["desarrolladores_opciones"])

        detalle_mes = construir_detalle_resultados_mes(
            fecha_inicio_mes, fecha_fin_mes, plaza_filtro, vendedor_filtro, plazas_permitidas,
            creador_extra_cotizaciones=creador_extra_cotizaciones, desarrollador_filtro=desarrollador_filtro,
            vendedores_permitidos=vendedores_permitidos, desarrolladores_permitidos=desarrolladores_permitidos,
        )
        clientes_nuevos_detalle.extend(detalle_mes["clientes_nuevos_detalle"])
        cotizaciones_por_estatus["vigente"].extend(detalle_mes["cotizaciones_vigentes"])
        cotizaciones_por_estatus["vencido"].extend(detalle_mes["cotizaciones_vencidas"])
        cotizaciones_por_estatus["ganada"].extend(detalle_mes["cotizaciones_ganadas"])
        cotizaciones_por_estatus["perdida"].extend(detalle_mes["cotizaciones_perdidas"])
        # La cuadrícula "Venta por cliente" (Ene..mes) ya de por sí muestra
        # el año corrido hasta un mes de referencia — se toma la del mes
        # más reciente elegido, que ya cubre todos los meses anteriores
        # marcados o no.
        detalle_ultimo_mes = detalle_mes
    db.close()

    clientes_nuevos_detalle.sort(key=lambda f: -f["profit"])
    cotizaciones_por_estatus["vigente"].sort(key=lambda f: f["fecha_vencimiento"] or date.max)
    cotizaciones_por_estatus["vencido"].sort(key=lambda f: f["fecha_vencimiento"] or date.max)
    cotizaciones_por_estatus["ganada"].sort(key=lambda f: f["ganada_desde"] or date.min, reverse=True)
    cotizaciones_por_estatus["perdida"].sort(key=lambda f: f["perdida_desde"] or date.min, reverse=True)
    ranking_desarrolladores = sorted(ranking_desarrolladores_map.values(), key=lambda r: (-r["profit"], -r["cotizaciones"]))

    return {
        "kpis": kpis,
        "resumen_vendedor": resumen_vendedor,
        "ranking_desarrolladores": ranking_desarrolladores,
        "plazas_opciones": sorted(plazas_opciones),
        "vendedores_opciones": sorted(vendedores_opciones),
        "desarrolladores_opciones": sorted(desarrolladores_opciones),
        "clientes_nuevos_detalle": clientes_nuevos_detalle,
        "cotizaciones_por_estatus": cotizaciones_por_estatus,
        "detalle_ultimo_mes": detalle_ultimo_mes,
    }


def fmt_moneda_compacta(v):
    if v is None:
        return "—"
    signo = "-" if v < 0 else ""
    a = abs(v)
    if a >= 1_000_000:
        return f"{signo}${a / 1_000_000:.1f}M"
    if a >= 1_000:
        return f"{signo}${a / 1000:.0f}K"
    return f"{signo}${a:.0f}"


def construir_svg_tendencia(puntos):
    """Arma a mano el SVG de la gráfica de tendencia: un solo panel con la
    línea del Resultado (+ su línea punteada de tendencia por regresión
    lineal simple) y, incrustadas debajo de ella en el mismo panel, barras
    con el Profit mensual — comparten el eje X (los mismos meses) pero el
    Profit NO tiene su propio eje Y con grid/números: son una capa de
    referencia visual a una escala independiente (como el panel de volumen
    en un gráfico de precio), no un segundo eje leído en la misma escala
    que el Resultado. Regresa None si no hay al menos 2 meses con Resultado
    calculado."""
    valores = [p["resultado"] for p in puntos]
    profits = [p.get("profit") for p in puntos]
    con_dato = [(i, v) for i, v in enumerate(valores) if v is not None]
    if len(con_dato) < 2:
        return None

    ancho, alto = 720, 220
    margen = {"top": 20, "right": 16, "bottom": 30, "left": 44}
    panel_h = alto - margen["top"] - margen["bottom"]
    plot_w = ancho - margen["left"] - margen["right"]
    n = len(puntos)
    paso_x = plot_w / (n - 1) if n > 1 else 0
    top = margen["top"]
    base = top + panel_h

    def x_de(i):
        return margen["left"] + i * paso_x

    # ---- Barras de Profit, incrustadas en el mismo panel: ocupan solo la
    # franja inferior (una fracción fija de panel_h), a su propia escala,
    # y se dibujan ANTES que la línea para que esta quede siempre encima y
    # legible. Sin grid ni números propios — solo tooltip al pasar el
    # mouse — para no simular un segundo eje comparable al del Resultado. ----
    franja_barras_h = panel_h * 0.34
    profits_con_dato = [v for v in profits if v is not None]
    max_profit = max(profits_con_dato) if profits_con_dato else 0
    y_max_profit = max_profit * 1.15 if max_profit > 0 else 1
    ancho_barra = min(paso_x * 0.42, 30)
    ultimo_profit_idx = next((i for i in range(n - 1, -1, -1) if profits[i] is not None), None)
    barras = []
    for i, v in enumerate(profits):
        if v is None:
            continue
        alto_barra = max((v / y_max_profit) * franja_barras_h, 2) if y_max_profit else 2
        y = base - alto_barra
        titulo = f"{puntos[i]['etiqueta']} · Profit: {fmt_moneda_compacta(v)}"
        barra = (
            f'<rect class="tendencia-barra" x="{x_de(i) - ancho_barra / 2:.1f}" y="{y:.1f}" '
            f'width="{ancho_barra:.1f}" height="{alto_barra:.1f}"><title>{titulo}</title></rect>'
        )
        if i == ultimo_profit_idx:
            barra += (
                f'<text class="tendencia-valor tendencia-valor--barra" x="{x_de(i):.1f}" y="{y - 6:.1f}" '
                f'text-anchor="middle">{fmt_moneda_compacta(v)}</text>'
            )
        barras.append(barra)

    # ---- Línea del Resultado (%), a escala completa del panel ----
    max_valor = max(v for _, v in con_dato)
    y_max = 20
    while y_max < max_valor * 1.15:
        y_max += 20

    def y_de(v):
        v = max(0, min(v, y_max))
        return top + panel_h - (v / y_max) * panel_h

    segmentos = []
    actual = []
    for i, v in enumerate(valores):
        if v is None:
            if len(actual) > 1:
                segmentos.append(actual)
            actual = []
            continue
        actual.append((x_de(i), y_de(v)))
    if len(actual) > 1:
        segmentos.append(actual)
    path_real = " ".join(
        "M" + " L".join(f"{x:.1f},{y:.1f}" for x, y in seg) for seg in segmentos
    )

    nn = len(con_dato)
    suma_x = sum(i for i, _ in con_dato)
    suma_y = sum(v for _, v in con_dato)
    suma_xy = sum(i * v for i, v in con_dato)
    suma_x2 = sum(i * i for i, _ in con_dato)
    denom = nn * suma_x2 - suma_x ** 2
    pendiente = (nn * suma_xy - suma_x * suma_y) / denom if denom else 0
    interseccion = (suma_y - pendiente * suma_x) / nn
    path_trend = (
        f"M{x_de(0):.1f},{y_de(interseccion):.1f} "
        f"L{x_de(n - 1):.1f},{y_de(interseccion + pendiente * (n - 1)):.1f}"
    )

    grid = []
    for frac in (0, 0.5, 1):
        y = top + panel_h - frac * panel_h
        grid.append(
            f'<line class="tendencia-grid" x1="{margen["left"]}" x2="{ancho - margen["right"]}" '
            f'y1="{y:.1f}" y2="{y:.1f}"></line>'
            f'<text class="tendencia-eje" x="{margen["left"] - 8}" y="{y + 3:.1f}" text-anchor="end">'
            f'{round(frac * y_max)}%</text>'
        )

    ultimo_con_dato = con_dato[-1][0]
    marcas = []
    for i, v in enumerate(valores):
        etiqueta_mes = (
            f'<text class="tendencia-eje" x="{x_de(i):.1f}" y="{alto - 8}" text-anchor="middle">'
            f'{puntos[i]["etiqueta"]}</text>'
        )
        if v is None:
            marcas.append(etiqueta_mes)
            continue
        radio = 5 if i == ultimo_con_dato else 3.5
        titulo = f"{puntos[i]['etiqueta']}: {v:.1f}%"
        marca = (
            f'<circle class="tendencia-punto" cx="{x_de(i):.1f}" cy="{y_de(v):.1f}" r="{radio}">'
            f"<title>{titulo}</title></circle>"
        )
        if i == ultimo_con_dato:
            ty = y_de(v) - 12 if y_de(v) > top + 16 else y_de(v) + 20
            marca += (
                f'<text class="tendencia-valor" x="{x_de(i):.1f}" y="{ty:.1f}" text-anchor="middle">'
                f"{v:.1f}%</text>"
            )
        marcas.append(etiqueta_mes + marca)

    area_id = "tendenciaArea"
    return f'''<svg class="tendencia-svg" viewBox="0 0 {ancho} {alto}" role="img" aria-label="Tendencia del Resultado y Profit por mes">
      <defs>
        <linearGradient id="{area_id}" x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stop-color="var(--brand)" stop-opacity="0.18"></stop>
          <stop offset="100%" stop-color="var(--brand)" stop-opacity="0"></stop>
        </linearGradient>
      </defs>
      {''.join(grid)}
      {''.join(barras)}
      <path class="tendencia-area" fill="url(#{area_id})" stroke="none"
        d="{path_real} L{x_de(len(valores) - 1):.1f},{top + panel_h} L{x_de(0):.1f},{top + panel_h} Z"></path>
      <path class="tendencia-linea-trend" d="{path_trend}"></path>
      <path class="tendencia-linea-real" d="{path_real}"></path>
      {''.join(marcas)}
    </svg>'''


def plazas_con_presupuesto(mes, plazas_permitidas=None):
    """Plazas que tienen al menos un vendedor con presupuesto capturado
    para ese mes (Catálogos → Presupuesto) — para el filtro de Plaza en
    Resultados no tiene caso ofrecer una plaza que de entrada no tiene
    meta ese mes (el Scorecard saldría en 'Sin ppto' en todo)."""
    db = get_db()
    plaza_por_vendedor = {normalizar(r["vendedor"]): r["plaza"] for r in db.execute("SELECT vendedor, plaza FROM catalogo_vendedores")}
    filas = db.execute(
        "SELECT DISTINCT vendedor FROM catalogo_presupuesto WHERE mes = %s AND vendedor IS NOT NULL AND presupuesto > 0",
        (mes,),
    ).fetchall()
    db.close()
    plazas = set()
    for r in filas:
        plaza = plaza_por_vendedor.get(normalizar(r["vendedor"]))
        if plaza and (plazas_permitidas is None or plaza in plazas_permitidas):
            plazas.add(plaza)
    return sorted(plazas)


def sumar_meses(fecha, meses):
    total = fecha.year * 12 + (fecha.month - 1) + meses
    anio, mes = total // 12, total % 12 + 1
    return date(anio, mes, min(fecha.day, calendar.monthrange(anio, mes)[1]))


def construir_eventos_cliente_nuevo(bookings_todos, meses_ventana=13, meses_cobertura_minima=12):
    """"Cliente nuevo" = no tuvo ningún booking en los `meses_ventana` meses
    previos y sí tiene uno en el mes evaluado — cuenta tanto su primera
    compra de siempre como una reactivación después de una ausencia larga
    (antes solo se veía el primer booking de toda la historia, así que un
    cliente que vuelve a comprar tras año y medio de inactividad nunca se
    contaba). `bookings_todos` debe traer TODOS los bookings de cada
    cliente (no solo el primero), con al menos cliente_servicio/vendedor/
    fecha (fecha como date, ya en hora local).

    `meses_cobertura_minima` es un resguardo APARTE, deliberadamente más
    chico que `meses_ventana`: cuánto historial hace falta tener capturado
    antes de un evento para siquiera confiar en el dato — si no, no hay
    forma de saber si de verdad no compró antes o si el historial
    simplemente no llega tan atrás. Con los 13 meses completos de
    `meses_ventana`, un cliente cuya primera compra de siempre cae a
    escasos días de que arrancó la captura de datos (caso real: Promotora
    Larba, primera compra 2026-01-30, datos desde 2025-01-01 — a 2 días de
    cumplir los 13 meses exactos) se descartaba aunque en la práctica es
    clarísimo que sí es nueva. 12 meses de cobertura ya alcanza para
    confiar en el dato sin quedar a expensas de ese filo de días."""
    fechas_todas = [r["fecha"] for r in bookings_todos if r["fecha"] is not None]
    if not fechas_todas:
        return []
    primer_dia_valido = sumar_meses(min(fechas_todas), meses_cobertura_minima)

    por_cliente = {}
    for r in bookings_todos:
        if r["fecha"] is None or not r["cliente_servicio"]:
            continue
        por_cliente.setdefault(normalizar(r["cliente_servicio"]), []).append(r)

    eventos = []
    for filas in por_cliente.values():
        filas.sort(key=lambda r: r["fecha"])
        anterior = None
        for r in filas:
            d = r["fecha"]
            es_nuevo = anterior is None or d >= sumar_meses(anterior, meses_ventana)
            if es_nuevo and d >= primer_dia_valido:
                eventos.append({"cliente_servicio": r["cliente_servicio"], "vendedor": r["vendedor"], "fecha": d})
            anterior = d
    return eventos


def construir_detalle_resultados_mes(
    fecha_inicio, fecha_fin, plaza_filtro, vendedor_filtro, plazas_permitidas=None, creador_extra_cotizaciones=None,
    desarrollador_filtro=None, vendedores_permitidos=None, desarrolladores_permitidos=None,
):
    """Detalle a nivel cliente/cotización para CRM → Resultados, acotado al
    mes elegido: roster de clientes asociados con su venta del mes (mismo
    patrón que construir_clientes_crm, pero con cant_booking/profit DE ESE
    MES en vez de histórico), clientes nuevos del mes con su detalle, y las
    cotizaciones creadas ese mes agrupadas por su estatus actual
    (calcular_estatus_cotizacion). Una sola conexión para todo, igual que
    construir_inicio_crm — contra Supabase abrir la conexión pesa más que
    las consultas."""
    hoy = datetime.now(TZ_LOCAL).date()
    db = get_db()
    plaza_por_vendedor = {
        normalizar(r["vendedor"]): r["plaza"]
        for r in db.execute("SELECT vendedor, plaza FROM catalogo_vendedores")
    }

    # Se trae todo el año en curso (enero al mes seleccionado) de una sola
    # vez y se agrupa por cliente+mes en Python — de ahí sale tanto el
    # detalle del mes seleccionado como la cuadrícula mensual Ene..mes de
    # la tabla "Venta por cliente".
    meses_del_anio = list(range(1, fecha_fin.month + 1))
    booking_por_cliente_por_mes = {}
    for r in db.execute(
        "SELECT cliente_servicio, fecha, profit FROM reporte_bookings "
        "WHERE cliente_servicio IS NOT NULL AND cliente_servicio <> '' "
        "AND fecha >= %s AND fecha < (%s::date + interval '1 day')",
        (date(fecha_inicio.year, 1, 1).isoformat(), fecha_fin.isoformat()),
    ):
        if r["fecha"] is None:
            continue
        d = r["fecha"].astimezone(TZ_LOCAL).date()
        ckey = normalizar(r["cliente_servicio"])
        agg = booking_por_cliente_por_mes.setdefault(ckey, {}).setdefault(d.month, {"cant": 0, "profit": 0.0})
        agg["cant"] += 1
        agg["profit"] += float(r["profit"] or 0)

    booking_por_cliente_mes = {
        ckey: por_mes[fecha_fin.month]
        for ckey, por_mes in booking_por_cliente_por_mes.items()
        if fecha_fin.month in por_mes
    }

    bookings_todos_cliente = db.execute("""
        SELECT cliente_servicio, vendedor, fecha
        FROM reporte_bookings
        WHERE cliente_servicio IS NOT NULL AND cliente_servicio <> ''
        ORDER BY cliente_servicio, fecha ASC
    """).fetchall()

    clientes_con_cotizacion_mes = set()
    for r in db.execute(
        "SELECT DISTINCT cliente_folio FROM crm_cotizaciones "
        "WHERE cliente_folio IS NOT NULL AND fecha_creacion >= %s AND fecha_creacion <= %s",
        (fecha_inicio.isoformat(), fecha_fin.isoformat()),
    ):
        clientes_con_cotizacion_mes.add(r["cliente_folio"])

    clientes_con_tarea_mes = set()
    for r in db.execute(
        "SELECT DISTINCT cliente_folio FROM crm_tareas "
        "WHERE tipo_contacto = 'cliente' AND cliente_folio IS NOT NULL AND fecha >= %s AND fecha <= %s",
        (fecha_inicio.isoformat(), fecha_fin.isoformat()),
    ):
        clientes_con_tarea_mes.add(r["cliente_folio"])

    filas_asignacion = db.execute(
        "SELECT folio, razon_social, vendedor, desarrollador FROM asignacion_de_clientes "
        "WHERE vendedor IS NOT NULL ORDER BY razon_social"
    ).fetchall()

    cotizaciones_raw = db.execute("""
        SELECT co.id, co.id_cotizacion, co.fecha_creacion, co.fecha_vencimiento, co.estatus, co.perdida_en,
               co.cliente_folio, co.cliente_prospecto, co.profit_estimado, cb.ganada_desde,
               ac.vendedor AS cliente_vendedor, ac.razon_social,
               f.nombre_firma, cu.email AS creador_correo, crp.vendedor_asociado AS creador_vendedor_asociado, crp.desarrollador_asociado AS creador_desarrollador_asociado
        FROM crm_cotizaciones co
        LEFT JOIN asignacion_de_clientes ac ON ac.folio = co.cliente_folio
        LEFT JOIN crm_firmas f ON f.user_id = co.creado_por_user_id
        LEFT JOIN auth.users cu ON cu.id = co.creado_por_user_id
        LEFT JOIN app_user_permissions crp ON crp.user_id = co.creado_por_user_id
        LEFT JOIN (
            SELECT cotizacion_id, MIN(aplicado_en) AS ganada_desde
            FROM crm_cotizacion_bookings GROUP BY cotizacion_id
        ) cb ON cb.cotizacion_id = co.id
        WHERE co.fecha_creacion >= %s AND co.fecha_creacion <= %s
    """, (fecha_inicio.isoformat(), fecha_fin.isoformat())).fetchall()
    db.close()

    plaza_filtro = plaza_filtro or ""
    vendedor_filtro_norm = normalizar(vendedor_filtro) if vendedor_filtro else ""
    vendedores_permitidos_norm = {normalizar(v) for v in vendedores_permitidos} if vendedores_permitidos is not None else None
    desarrollador_por_cliente = {normalizar(r["razon_social"]): r["desarrollador"] for r in filas_asignacion}

    # ---- Tabla: roster de clientes asociados con su venta del mes ----
    resumen_clientes = []
    for r in filas_asignacion:
        vkey = normalizar(r["vendedor"])
        plaza = plaza_por_vendedor.get(vkey, "#N/D")
        if plazas_permitidas is not None and plaza not in plazas_permitidas:
            continue
        if plaza_filtro and plaza != plaza_filtro:
            continue
        if vendedor_filtro_norm and vkey != vendedor_filtro_norm:
            continue
        if vendedores_permitidos_norm is not None and vkey not in vendedores_permitidos_norm:
            continue
        if desarrollador_filtro and not coincide_desarrollador(desarrollador_filtro, r["desarrollador"]):
            continue
        if desarrolladores_permitidos is not None and not any(
            coincide_desarrollador(d, r["desarrollador"]) for d in desarrolladores_permitidos
        ):
            continue
        ckey = normalizar(r["razon_social"])
        agg = booking_por_cliente_mes.get(ckey, {"cant": 0, "profit": 0.0})
        tiene_cotizacion = r["folio"] in clientes_con_cotizacion_mes
        tiene_tarea = r["folio"] in clientes_con_tarea_mes
        meses_cliente = booking_por_cliente_por_mes.get(ckey, {})
        total_anio = sum(meses_cliente[m]["profit"] for m in meses_del_anio if m in meses_cliente)
        resumen_clientes.append({
            "folio": r["folio"],
            "cliente": r["razon_social"],
            "desarrollador": r["desarrollador"] or "Sin asignar",
            "cant_booking": agg["cant"],
            "profit": round(agg["profit"], 2),
            "total_anio": round(total_anio, 2),
            "activo": agg["cant"] > 0 or tiene_cotizacion or tiene_tarea,
            "meses": [
                {
                    "etiqueta": MESES_ES[m - 1][:3],
                    "profit": round(meses_cliente[m]["profit"], 2) if m in meses_cliente else None,
                }
                for m in meses_del_anio
            ],
        })
    resumen_clientes.sort(key=lambda f: -f["total_anio"])

    clientes_distintos_venta = len(booking_por_cliente_mes)
    clientes_asociados_total = len(resumen_clientes)
    clientes_con_venta = sum(1 for f in resumen_clientes if f["cant_booking"] > 0)
    clientes_con_venta_pct = (clientes_con_venta / clientes_asociados_total * 100) if clientes_asociados_total else None

    # ---- Tabla: clientes nuevos del mes (mismo criterio que la tarjeta
    # "Clientes nuevos" de Inicio: no tuvo ningún booking en los 13 meses
    # previos y sí tiene uno en el mes evaluado — cuenta tanto su primera
    # compra de siempre como una reactivación tras una ausencia larga) ----
    eventos_cliente_nuevo = construir_eventos_cliente_nuevo([
        {"cliente_servicio": r["cliente_servicio"], "vendedor": r["vendedor"], "fecha": r["fecha"].astimezone(TZ_LOCAL).date()}
        for r in bookings_todos_cliente if r["fecha"] is not None
    ])

    clientes_nuevos_detalle = []
    for r in eventos_cliente_nuevo:
        d = r["fecha"]
        if d < fecha_inicio or d > fecha_fin:
            continue
        vendedor = r["vendedor"] or "#N/D"
        plaza = plaza_por_vendedor.get(normalizar(vendedor), "#N/D")
        if plazas_permitidas is not None and plaza not in plazas_permitidas:
            continue
        if plaza_filtro and plaza != plaza_filtro:
            continue
        if vendedor_filtro_norm and normalizar(vendedor) != vendedor_filtro_norm:
            continue
        if vendedores_permitidos_norm is not None and normalizar(vendedor) not in vendedores_permitidos_norm:
            continue
        if desarrollador_filtro and not coincide_desarrollador(
            desarrollador_filtro, desarrollador_por_cliente.get(normalizar(r["cliente_servicio"]))
        ):
            continue
        if desarrolladores_permitidos is not None and not any(
            coincide_desarrollador(d, desarrollador_por_cliente.get(normalizar(r["cliente_servicio"])))
            for d in desarrolladores_permitidos
        ):
            continue
        agg = booking_por_cliente_mes.get(normalizar(r["cliente_servicio"]), {"cant": 0, "profit": 0.0})
        clientes_nuevos_detalle.append({
            "cliente": r["cliente_servicio"],
            "fecha_creacion": d,
            "cant_booking": agg["cant"],
            "profit": round(agg["profit"], 2),
        })
    clientes_nuevos_detalle.sort(key=lambda f: -f["profit"])

    # ---- Tablas de cotizaciones creadas el mes, por estatus actual ----
    creador_extra_lower = creador_extra_cotizaciones.lower() if creador_extra_cotizaciones else None
    # Mismo criterio que construir_inicio_crm: lo que registra la persona
    # configurada como "creador extra" del usuario en sesión (p.ej. Claudia
    # Castro para Fabiola Retana) se ve siempre, aunque sea un prospecto.
    try:
        creador_visible = creador_extra_cotizaciones_usuario()
    except Exception:
        creador_visible = None
    creador_visible_lower = creador_visible.lower() if creador_visible else None
    cotizaciones_por_estatus = {"vigente": [], "vencido": [], "ganada": [], "perdida": []}
    for r in cotizaciones_raw:
        es_creador_extra = bool(
            creador_extra_lower and r["creador_correo"] and r["creador_correo"].lower() == creador_extra_lower
        )
        es_visible_extra = bool(creador_visible_lower and (r["creador_correo"] or "").lower() == creador_visible_lower)
        if not es_creador_extra:
            if r["cliente_folio"] is not None:
                plaza = plaza_por_vendedor.get(normalizar(r["cliente_vendedor"]), "#N/D")
            else:
                plaza = None
            if plazas_permitidas is not None and plaza not in plazas_permitidas and not es_visible_extra:
                continue
            if plaza_filtro and plaza != plaza_filtro and not es_visible_extra:
                continue
        # El vendedor asociado a la cuenta que creó la cotización (Catálogos
        # → Visualización de Plazas) manda sobre la firma capturada o el
        # nombre derivado del correo: es el vínculo explícito cuenta→vendedor
        # que ya usa vendedor_forzado_usuario(), así que siempre calza contra
        # las llaves de catalogo_vendedores. Antes, cruzar por firma/correo
        # fallaba en cuanto el nombre derivado del correo no coincidía letra
        # por letra con el catálogo (p.ej. "aide.covarrubias@..." -> "Aide
        # Covarrubias" vs "AIDEE COVARRUBIAS" en el catálogo), y la
        # cotización desaparecía de Resultados para ese mismo vendedor.
        identidad_mostrar = (
            r["creador_vendedor_asociado"] or r["creador_desarrollador_asociado"] or quitar_titulo(r["nombre_firma"]) or nombre_desde_correo(r["creador_correo"])
        )
        if es_creador_extra and vendedor_filtro_norm:
            identidad_mostrar = vendedor_filtro
        elif vendedor_filtro_norm and normalizar(identidad_mostrar) != vendedor_filtro_norm:
            continue
        elif desarrollador_filtro and normalizar(identidad_mostrar) != normalizar(desarrollador_filtro):
            continue
        elif vendedores_permitidos_norm is not None or desarrolladores_permitidos is not None:
            identidad_norm = normalizar(identidad_mostrar)
            desarrolladores_permitidos_norm_local = (
                {normalizar(d) for d in desarrolladores_permitidos} if desarrolladores_permitidos is not None else None
            )
            permitido_por_lista = (
                (vendedores_permitidos_norm is not None and identidad_norm in vendedores_permitidos_norm)
                or (desarrolladores_permitidos_norm_local is not None and identidad_norm in desarrolladores_permitidos_norm_local)
            )
            if not permitido_por_lista:
                continue
        estatus = calcular_estatus_cotizacion(r["estatus"], r["fecha_vencimiento"], r["ganada_desde"] is not None, hoy)
        cotizaciones_por_estatus[estatus].append({
            "id": r["id"],
            "id_cotizacion": r["id_cotizacion"],
            "cliente": r["razon_social"] or r["cliente_prospecto"] or "Prospecto",
            "identidad": identidad_mostrar or "#N/D",
            "fecha_creacion": r["fecha_creacion"],
            "fecha_vencimiento": r["fecha_vencimiento"],
            "dias_restantes": (r["fecha_vencimiento"] - hoy).days if r["fecha_vencimiento"] else None,
            "ganada_desde": r["ganada_desde"].astimezone(TZ_LOCAL).date() if r["ganada_desde"] else None,
            "perdida_desde": r["perdida_en"].astimezone(TZ_LOCAL).date() if r["perdida_en"] else None,
            "profit_estimado": float(r["profit_estimado"]) if r["profit_estimado"] is not None else None,
        })
    # Vigentes/vencidas ordenadas por fecha de vencimiento (lo más urgente o
    # lo vencido hace más tiempo primero); ganadas/perdidas por su propia
    # fecha de cierre, la más reciente primero.
    cotizaciones_por_estatus["vigente"].sort(key=lambda f: f["fecha_vencimiento"] or date.max)
    cotizaciones_por_estatus["vencido"].sort(key=lambda f: f["fecha_vencimiento"] or date.max)
    cotizaciones_por_estatus["ganada"].sort(key=lambda f: f["ganada_desde"] or date.min, reverse=True)
    cotizaciones_por_estatus["perdida"].sort(key=lambda f: f["perdida_desde"] or date.min, reverse=True)

    totales_por_mes = [
        round(sum((f["meses"][idx]["profit"] or 0) for f in resumen_clientes), 2)
        for idx in range(len(meses_del_anio))
    ]

    return {
        "resumen_clientes": resumen_clientes,
        "meses_etiquetas": [MESES_ES[m - 1][:3] for m in meses_del_anio],
        "totales_por_mes": totales_por_mes,
        "total_general": round(sum(totales_por_mes), 2),
        "clientes_distintos_venta": clientes_distintos_venta,
        "clientes_asociados_total": clientes_asociados_total,
        "clientes_con_venta": clientes_con_venta,
        "clientes_con_venta_pct": clientes_con_venta_pct,
        "clientes_nuevos_detalle": clientes_nuevos_detalle,
        "cotizaciones_vigentes": cotizaciones_por_estatus["vigente"],
        "cotizaciones_vencidas": cotizaciones_por_estatus["vencido"],
        "cotizaciones_ganadas": cotizaciones_por_estatus["ganada"],
        "cotizaciones_perdidas": cotizaciones_por_estatus["perdida"],
    }


def rango_periodo_crm(periodo, hoy, fecha_inicio_custom=None, fecha_fin_custom=None):
    """Regresa (fecha_inicio, fecha_fin) como date para el periodo elegido
    en CRM → Inicio. 'personalizado' usa las fechas que venga del filtro,
    saneadas a un rango válido (inicio <= fin)."""
    if periodo == "hoy":
        return hoy, hoy
    if periodo == "semana":
        return hoy - timedelta(days=hoy.weekday()), hoy
    if periodo == "personalizado" and fecha_inicio_custom and fecha_fin_custom:
        ini, fin = fecha_inicio_custom, fecha_fin_custom
        return (ini, fin) if ini <= fin else (fin, ini)
    return hoy.replace(day=1), hoy


def construir_inicio_crm(
    periodo, fecha_inicio, fecha_fin, plaza_filtro, vendedor_filtro, plazas_permitidas=None, db=None,
    creador_extra_cotizaciones=None, desarrollador_filtro=None,
    vendedores_permitidos=None, desarrolladores_permitidos=None,
    creador_visible=None,
):
    """Dashboard de CRM → Inicio: actividad de cotización (crm_cotizaciones)
    y de cierre (reporte_bookings) del periodo elegido, comparada contra el
    mismo tramo del periodo anterior; más una tendencia diaria fija de los
    últimos 30 días y alertas de vencimiento. Respeta las mismas
    plazas_permitidas que el resto del CRM, y además Plaza/Vendedor/
    Desarrollador del filtro. El cruce cotización↔vendedor es por nombre
    (firma capturada, o si no hay, un nombre derivado del correo de login)
    — es un cruce por mejor esfuerzo, no una relación garantizada en la
    base. `desarrollador_filtro` solo restringe lo que sí tiene esa
    atribución (bookings vía reporte_bookings.ejecutivo, y cotizaciones vía
    el creador asociado a un desarrollador) — Clientes nuevos y Actividades
    (crm_tareas) no tienen ejecutivo capturado, así que ese filtro no les
    aplica (igual que hoy vendedor_filtro tampoco filtra nada que no tenga
    vendedor).

    `db`: conexión ya abierta opcional — para cuando el llamador necesita
    llamar esta función varias veces seguidas (la tendencia de Resultados,
    un mes a la vez) y quiere reutilizar una sola conexión en vez de abrir
    una por llamada (contra un Postgres remoto eso pesa más que las
    consultas mismas). Si se pasa, esta función NO la cierra — es
    responsabilidad de quien la abrió."""
    hoy = datetime.now(TZ_LOCAL).date()
    dias_periodo = (fecha_fin - fecha_inicio).days + 1
    if periodo == "mes":
        # "Mes a la fecha" se compara contra el mismo tramo de días del mes
        # calendario anterior (1-18 ago vs 1-18 jul), no contra una ventana
        # genérica de N días inmediatamente antes: esa ventana cruzaría a
        # mitad de julio y no correspondería a ningún periodo real.
        anio_ant = fecha_inicio.year if fecha_inicio.month > 1 else fecha_inicio.year - 1
        mes_ant = fecha_inicio.month - 1 if fecha_inicio.month > 1 else 12
        ultimo_dia_mes_ant = calendar.monthrange(anio_ant, mes_ant)[1]
        fecha_inicio_anterior = date(anio_ant, mes_ant, 1)
        mes_completo = fecha_fin.day == calendar.monthrange(fecha_fin.year, fecha_fin.month)[1]
        fecha_fin_anterior = date(anio_ant, mes_ant, ultimo_dia_mes_ant if mes_completo else min(fecha_fin.day, ultimo_dia_mes_ant))
    elif periodo in ("hoy", "semana"):
        # Se compara contra el mismo tramo de la semana pasada (exactamente
        # 7 días antes), no contra los días inmediatamente anteriores: así
        # "Hoy" se compara contra el mismo día de la semana anterior, y la
        # semana laboral (lunes-viernes) contra la semana laboral previa,
        # sin cruzar al fin de semana.
        fecha_inicio_anterior = fecha_inicio - timedelta(days=7)
        fecha_fin_anterior = fecha_fin - timedelta(days=7)
    else:
        fecha_fin_anterior = fecha_inicio - timedelta(days=1)
        fecha_inicio_anterior = fecha_fin_anterior - timedelta(days=dias_periodo - 1)
    ventana_inicio = fecha_inicio_anterior
    ventana_fin = fecha_fin

    # Una sola conexión para las seis consultas: contra un Postgres remoto
    # (Supabase) abrir la conexión pesa más que ejecutar la consulta, así
    # que abrir una por tabla sería más lento que ni cachear. Cinco de las
    # seis no dependen del periodo pedido (traen catálogos completos o todo
    # el historial) y se memorizan un rato corto para que llamadas
    # repetidas en la misma carga de página (p. ej. la tendencia de 6 meses
    # de Resultados, que llama a esta función una vez por mes) reutilicen
    # el resultado en vez de volver a pegarle a la misma tabla completa.
    db_propia = db is None
    db = db or get_db()
    vendedores_catalogo = consulta_sql_cacheada(
        "vendedores_catalogo", 60, "SELECT vendedor, plaza FROM catalogo_vendedores ORDER BY vendedor", db=db
    )
    plaza_por_vendedor = {normalizar(r["vendedor"]): r["plaza"] for r in vendedores_catalogo}
    desarrolladores_catalogo_raw = consulta_sql_cacheada(
        "desarrolladores_catalogo", 60,
        "SELECT desarrollador, plaza FROM catalogo_desarrolladores ORDER BY desarrollador", db=db,
    )
    # "AV2 CUSTOMER" (plaza "Sin Customer") es un valor genérico que
    # reporte_bookings.ejecutivo trae por default cuando el booking no tiene
    # un desarrollador real asignado — no es una persona. Dejarlo pasar como
    # si fuera un desarrollador más duplicaba en "Actividad por desarrollador"
    # exactamente los mismos bookings/profit que ya se ven por su vendedor en
    # "Actividad por usuario". Se excluye del catálogo (para que no aparezca
    # en el selector del filtro) y también de "ejecutivo" más abajo (para que
    # no cuente como si fuera un desarrollador real en ningún cálculo).
    desarrolladores_genericos_norm = {
        normalizar(r["desarrollador"]) for r in desarrolladores_catalogo_raw if r["plaza"] == "Sin Customer"
    }
    desarrolladores_catalogo = [r for r in desarrolladores_catalogo_raw if r["plaza"] != "Sin Customer"]
    plaza_por_desarrollador = {normalizar(r["desarrollador"]): r["plaza"] for r in desarrolladores_catalogo}

    bookings = db.execute(
        "SELECT vendedor, ejecutivo, fecha, venta, profit FROM reporte_bookings "
        "WHERE fecha >= %s AND fecha < (%s::date + interval '1 day')",
        (ventana_inicio.isoformat(), ventana_fin.isoformat()),
    ).fetchall()

    # Para "Clientes nuevos" se necesita TODO el historial de bookings de
    # cada cliente (no solo de la ventana del periodo) — si no, no se puede
    # distinguir un cliente genuinamente nuevo/reactivado (sin compras en
    # los últimos 13 meses) de uno recurrente que simplemente no compró en
    # la ventana anterior.
    bookings_todos_cliente = consulta_sql_cacheada(
        "bookings_todos_cliente", 60, """
            SELECT cliente_servicio, vendedor, fecha
            FROM reporte_bookings
            WHERE cliente_servicio IS NOT NULL AND cliente_servicio <> ''
            ORDER BY cliente_servicio, fecha ASC
        """, db=db,
    )

    cotizaciones = consulta_sql_cacheada(
        "cotizaciones_crm_todas", 30, """
            SELECT co.id, co.id_cotizacion, co.fecha_creacion, co.fecha_vencimiento,
                   co.cliente_folio, co.cliente_prospecto, co.nombre_cotizacion,
                   co.estatus, co.perdida_en, cb.ganada_desde, co.creado_por_user_id,
                   ac.vendedor AS cliente_vendedor, ac.razon_social,
                   f.nombre_firma, cu.email AS creador_correo, crp.vendedor_asociado AS creador_vendedor_asociado, crp.desarrollador_asociado AS creador_desarrollador_asociado
            FROM crm_cotizaciones co
            LEFT JOIN asignacion_de_clientes ac ON ac.folio = co.cliente_folio
            LEFT JOIN crm_firmas f ON f.user_id = co.creado_por_user_id
            LEFT JOIN auth.users cu ON cu.id = co.creado_por_user_id
            LEFT JOIN app_user_permissions crp ON crp.user_id = co.creado_por_user_id
            LEFT JOIN (
                SELECT cotizacion_id, MIN(aplicado_en) AS ganada_desde
                FROM crm_cotizacion_bookings GROUP BY cotizacion_id
            ) cb ON cb.cotizacion_id = co.id
        """, db=db,
    )
    db_presupuesto_vendedor = consulta_sql_cacheada(
        "presupuesto_vendedor_todos", 60,
        "SELECT mes, vendedor, presupuesto FROM catalogo_presupuesto WHERE vendedor IS NOT NULL", db=db,
    )
    tareas_autorizadas = consulta_sql_cacheada(
        "tareas_todas_v3", 30, """
            SELECT t.fecha, t.vendedor, a.nombre AS actividad, t.creado_por_user_id, t.autorizada,
                   f.nombre_firma, cu.email AS creador_correo,
                   crp.vendedor_asociado AS creador_vendedor_asociado,
                   crp.desarrollador_asociado AS creador_desarrollador_asociado
            FROM crm_tareas t
            JOIN crm_actividades a ON a.id = t.actividad_id
            LEFT JOIN crm_firmas f ON f.user_id = t.creado_por_user_id
            LEFT JOIN auth.users cu ON cu.id = t.creado_por_user_id
            LEFT JOIN app_user_permissions crp ON crp.user_id = t.creado_por_user_id
        """, db=db,
    )
    if db_propia:
        db.close()

    plaza_filtro = plaza_filtro or ""
    vendedor_filtro_norm = normalizar(vendedor_filtro) if vendedor_filtro else ""
    desarrollador_filtro_norm = normalizar(desarrollador_filtro) if desarrollador_filtro else ""
    vendedores_permitidos_norm = {normalizar(v) for v in vendedores_permitidos} if vendedores_permitidos is not None else None
    desarrolladores_permitidos_norm = {normalizar(d) for d in desarrolladores_permitidos} if desarrolladores_permitidos is not None else None

    filas_booking = []
    for r in bookings:
        fecha = r["fecha"]
        if fecha is None:
            continue
        d = fecha.astimezone(TZ_LOCAL).date()
        vendedor = r["vendedor"] or "#N/D"
        plaza = plaza_por_vendedor.get(normalizar(vendedor), "#N/D")
        ejecutivo = normalizar(r["ejecutivo"]) or None
        if ejecutivo in desarrolladores_genericos_norm:
            ejecutivo = None
        if plazas_permitidas is not None and plaza not in plazas_permitidas:
            continue
        if plaza_filtro and plaza != plaza_filtro:
            continue
        if vendedor_filtro_norm and normalizar(vendedor) != vendedor_filtro_norm:
            continue
        if vendedores_permitidos_norm is not None and normalizar(vendedor) not in vendedores_permitidos_norm:
            continue
        if desarrollador_filtro_norm and ejecutivo != desarrollador_filtro_norm:
            continue
        if desarrolladores_permitidos_norm is not None and ejecutivo not in desarrolladores_permitidos_norm:
            continue
        filas_booking.append({
            "d": d, "vendedor": vendedor, "plaza": plaza,
            "ejecutivo": r["ejecutivo"] if ejecutivo else None,
            "plaza_desarrollador": plaza_por_desarrollador.get(ejecutivo, "#N/D") if ejecutivo else None,
            "venta": float(r["venta"] or 0), "profit": float(r["profit"] or 0),
        })

    # Cliente nuevo = no tuvo ningún booking en los 13 meses previos y sí
    # tiene uno en el mes evaluado — cuenta tanto su primera compra de
    # siempre como una reactivación tras una ausencia larga (antes solo se
    # veía el primer booking de toda la historia, así que un cliente que
    # vuelve a comprar tras año y medio de inactividad nunca se contaba).
    eventos_cliente_nuevo = construir_eventos_cliente_nuevo([
        {"cliente_servicio": r["cliente_servicio"], "vendedor": r["vendedor"], "fecha": r["fecha"].astimezone(TZ_LOCAL).date()}
        for r in bookings_todos_cliente if r["fecha"] is not None
    ])

    filas_cliente_nuevo = []
    for r in eventos_cliente_nuevo:
        vendedor = r["vendedor"] or "#N/D"
        plaza = plaza_por_vendedor.get(normalizar(vendedor), "#N/D")
        if plazas_permitidas is not None and plaza not in plazas_permitidas:
            continue
        if plaza_filtro and plaza != plaza_filtro:
            continue
        if vendedor_filtro_norm and normalizar(vendedor) != vendedor_filtro_norm:
            continue
        if vendedores_permitidos_norm is not None and normalizar(vendedor) not in vendedores_permitidos_norm:
            continue
        filas_cliente_nuevo.append({"d": r["fecha"], "vendedor": vendedor, "cliente": r["cliente_servicio"]})

    # Achieved real de las categorías "Activities" del Scorecard (Customer
    # Facing Visit / Virtual Meeting): solo cuentan las tareas ya
    # autorizadas (ver crm_tarea_autorizar) — una tarea capturada pero sin
    # autorizar no suma todavía.
    usuario_id_actual = session.get("usuario_id")
    # creador_visible: correo de alguien cuyas cotizaciones y tareas este
    # usuario ve siempre, sin importar plaza (p.ej. Fabiola Retana ve lo que
    # registra su Sales Support Claudia Castro, aunque sea un prospecto sin
    # plaza). A diferencia de creador_extra_cotizaciones, NO se le atribuye
    # a quien mira: conserva la identidad de quien lo creó.
    if creador_visible is None:
        try:
            creador_visible = creador_extra_cotizaciones_usuario()
        except Exception:
            creador_visible = None
    creador_visible_lower = creador_visible.lower() if creador_visible else None
    # Personas fuera del catálogo (p.ej. Sales Support) con actividad visible
    # para este usuario: se agregan al selector de persona.
    identidades_con_actividad = {}
    filas_tarea = []
    filas_tarea_pendiente = []
    for r in tareas_autorizadas:
        if r["fecha"] is None:
            continue
        d = r["fecha"]
        # La tarea cuenta para QUIEN LA CREÓ (no para el vendedor al que se
        # le registró): misma identidad que las cotizaciones — vendedor o
        # desarrollador asociado a la cuenta creadora, luego firma/correo.
        identidad_mostrar = (
            r["creador_vendedor_asociado"] or r["creador_desarrollador_asociado"]
            or quitar_titulo(r["nombre_firma"]) or (nombre_desde_correo(r["creador_correo"]) if r["creador_correo"] else None)
            or r["vendedor"] or "#N/D"
        )
        identidad = normalizar(identidad_mostrar)
        # Plaza: la del creador si es vendedor catalogado; si no (p. ej. un
        # desarrollador), la del vendedor de la tarea.
        plaza = plaza_por_vendedor.get(identidad) or plaza_por_vendedor.get(normalizar(r["vendedor"] or ""), "#N/D")
        es_creacion_propia = bool(usuario_id_actual and str(r["creado_por_user_id"] or "") == str(usuario_id_actual))
        es_visible_extra = bool(creador_visible_lower and (r["creador_correo"] or "").lower() == creador_visible_lower)
        if not (es_creacion_propia or es_visible_extra):
            if plazas_permitidas is not None and plaza not in plazas_permitidas:
                continue
            if plaza_filtro and plaza != plaza_filtro:
                continue
        identidades_con_actividad.setdefault(identidad, identidad_mostrar)
        if vendedor_filtro_norm and identidad != vendedor_filtro_norm:
            continue
        if desarrollador_filtro_norm and identidad != desarrollador_filtro_norm:
            continue
        if vendedores_permitidos_norm is not None or desarrolladores_permitidos_norm is not None:
            if not (
                (vendedores_permitidos_norm is not None and identidad in vendedores_permitidos_norm)
                or (desarrolladores_permitidos_norm is not None and identidad in desarrolladores_permitidos_norm)
            ):
                continue
        fila_t = {"d": d, "vendedor": identidad_mostrar, "plaza": plaza, "actividad": normalizar(r["actividad"])}
        # Solo las autorizadas suman al Scorecard; las demás se cuentan
        # aparte en la tarjeta "Tareas por aprobar" de Inicio.
        (filas_tarea if r["autorizada"] else filas_tarea_pendiente).append(fila_t)

    creador_extra_lower = creador_extra_cotizaciones.lower() if creador_extra_cotizaciones else None
    filas_cot = []
    for r in cotizaciones:
        d = r["fecha_creacion"]
        if d is None:
            continue
        # Excepción puntual (Catálogos → Visualización de Plazas): las
        # cotizaciones creadas por este correo cuentan como si fueran del
        # vendedor filtrado (vendedor_filtro), sin importar el cliente al
        # que pertenezcan ni su plaza — por eso se salta el filtro de
        # plaza/identidad normal y se le reasigna la identidad.
        es_creador_extra = bool(
            creador_extra_lower and r["creador_correo"] and r["creador_correo"].lower() == creador_extra_lower
        )
        # Lo que YO mismo creé siempre se ve, sin importar plaza — mismo
        # criterio que ya aplica construir_cotizaciones_crm (es_creacion_propia):
        # un prospecto (cliente_folio nulo) no tiene plaza de la que heredar
        # ninguna, así que a alguien restringido por plaza sus propios
        # prospectos le desaparecían de Inicio/Resultados (0 cotizaciones
        # creadas aunque sí las tuviera esa semana).
        es_creacion_propia = bool(usuario_id_actual and str(r["creado_por_user_id"] or "") == str(usuario_id_actual))
        es_visible_extra = bool(creador_visible_lower and (r["creador_correo"] or "").lower() == creador_visible_lower)
        if not (es_creador_extra or es_creacion_propia):
            if r["cliente_folio"] is not None:
                plaza = plaza_por_vendedor.get(normalizar(r["cliente_vendedor"]), "#N/D")
            else:
                plaza = None
            if plazas_permitidas is not None and plaza not in plazas_permitidas and not es_visible_extra:
                continue
            if plaza_filtro and plaza != plaza_filtro and not es_visible_extra:
                continue
        # El vendedor asociado a la cuenta que creó la cotización manda sobre
        # la firma capturada o el nombre derivado del correo — ver la nota
        # en construir_detalle_resultados_mes: cruzar solo por nombre podía
        # dejar cotizaciones reales sin contar para su propio vendedor.
        identidad_mostrar = (
            r["creador_vendedor_asociado"] or r["creador_desarrollador_asociado"] or quitar_titulo(r["nombre_firma"]) or nombre_desde_correo(r["creador_correo"])
        )
        identidad = normalizar(identidad_mostrar)
        if not es_creador_extra:
            identidades_con_actividad.setdefault(identidad, identidad_mostrar)
        if es_creador_extra and vendedor_filtro_norm:
            identidad_mostrar = vendedor_filtro
            identidad = vendedor_filtro_norm
        else:
            if vendedor_filtro_norm and identidad != vendedor_filtro_norm:
                continue
            # La identidad de una cotización es un solo valor (vendedor O
            # desarrollador asociado al creador, nunca ambos) — si se filtra
            # por los dos a la vez, ninguna cotización puede cumplir las dos
            # cosas simultáneamente, lo cual es correcto (no un bug).
            if desarrollador_filtro_norm and identidad != desarrollador_filtro_norm:
                continue
            # Vendedores/Desarrolladores permitidos (Sales Support / Team
            # Leader): a diferencia de arriba, aquí basta con calzar en
            # CUALQUIERA de las dos listas, porque a esta persona sí se le
            # puede haber dado seguimiento a un grupo de vendedores Y de
            # desarrolladores a la vez.
            if vendedores_permitidos_norm is not None or desarrolladores_permitidos_norm is not None:
                permitido_por_lista = (
                    (vendedores_permitidos_norm is not None and identidad in vendedores_permitidos_norm)
                    or (desarrolladores_permitidos_norm is not None and identidad in desarrolladores_permitidos_norm)
                )
                if not permitido_por_lista:
                    continue
        filas_cot.append({
            "d": d, "id": r["id"], "id_cotizacion": r["id_cotizacion"],
            "cliente": r["razon_social"] or r["cliente_prospecto"] or "Prospecto",
            "nombre_cotizacion": r["nombre_cotizacion"] or "",
            "fecha_vencimiento": r["fecha_vencimiento"],
            "identidad": identidad, "identidad_mostrar": identidad_mostrar or "#N/D",
            "ganada_desde": r["ganada_desde"].astimezone(TZ_LOCAL).date() if r["ganada_desde"] else None,
            "perdida_desde": r["perdida_en"].astimezone(TZ_LOCAL).date() if r["estatus"] == "perdida" and r["perdida_en"] else None,
        })

    def en_rango(filas, ini, fin):
        return [f for f in filas if ini <= f["d"] <= fin]

    def en_rango_campo(filas, campo, ini, fin):
        return [f for f in filas if f[campo] is not None and ini <= f[campo] <= fin]

    booking_periodo = en_rango(filas_booking, fecha_inicio, fecha_fin)
    booking_anterior = en_rango(filas_booking, fecha_inicio_anterior, fecha_fin_anterior)
    cot_periodo = en_rango(filas_cot, fecha_inicio, fecha_fin)
    cot_anterior = en_rango(filas_cot, fecha_inicio_anterior, fecha_fin_anterior)
    clientes_nuevos_periodo = en_rango(filas_cliente_nuevo, fecha_inicio, fecha_fin)
    clientes_nuevos_anterior = en_rango(filas_cliente_nuevo, fecha_inicio_anterior, fecha_fin_anterior)
    clientes_nuevos_detalle = sorted(
        [{"cliente": f["cliente"], "vendedor": f["vendedor"], "fecha": f["d"]} for f in clientes_nuevos_periodo],
        key=lambda f: f["fecha"], reverse=True,
    )
    tareas_periodo = en_rango(filas_tarea, fecha_inicio, fecha_fin)
    tareas_anterior = en_rango(filas_tarea, fecha_inicio_anterior, fecha_fin_anterior)

    def contar_actividad(filas, nombre):
        return sum(1 for f in filas if f["actividad"] == normalizar(nombre))
    cfv_periodo, cfv_anterior = contar_actividad(tareas_periodo, "CUSTOMER FACING VISIT"), contar_actividad(tareas_anterior, "CUSTOMER FACING VISIT")
    vm_periodo, vm_anterior = contar_actividad(tareas_periodo, "VIRTUAL MEETING"), contar_actividad(tareas_anterior, "VIRTUAL MEETING")
    # Calls no pasa por autorización: cuenta autorizadas + pendientes.
    calls_periodo = contar_actividad(tareas_periodo, "CALLS") + contar_actividad(en_rango(filas_tarea_pendiente, fecha_inicio, fecha_fin), "CALLS")
    calls_anterior = contar_actividad(tareas_anterior, "CALLS") + contar_actividad(en_rango(filas_tarea_pendiente, fecha_inicio_anterior, fecha_fin_anterior), "CALLS")
    actividades_bitacora = {normalizar("CUSTOMER FACING VISIT"), normalizar("VIRTUAL MEETING")}
    pend_periodo = sum(1 for f in en_rango(filas_tarea_pendiente, fecha_inicio, fecha_fin) if f["actividad"] in actividades_bitacora)
    pend_anterior = sum(1 for f in en_rango(filas_tarea_pendiente, fecha_inicio_anterior, fecha_fin_anterior) if f["actividad"] in actividades_bitacora)

    # Ganadas/Perdidas se cuentan por cuándo pasó eso (primer booking
    # aplicado / cuándo se marcó perdida), no por cuándo se creó la
    # cotización — es una métrica de "actividad de cierre" del periodo,
    # igual que Venta/Profit ya lo son para bookings.
    ganadas_periodo = en_rango_campo(filas_cot, "ganada_desde", fecha_inicio, fecha_fin)
    ganadas_anterior = en_rango_campo(filas_cot, "ganada_desde", fecha_inicio_anterior, fecha_fin_anterior)
    perdidas_periodo = en_rango_campo(filas_cot, "perdida_desde", fecha_inicio, fecha_fin)
    perdidas_anterior = en_rango_campo(filas_cot, "perdida_desde", fecha_inicio_anterior, fecha_fin_anterior)

    def delta_pct(actual, anterior):
        if not anterior:
            return None
        return (actual - anterior) / anterior * 100

    venta_periodo = sum(f["venta"] for f in booking_periodo)
    venta_anterior = sum(f["venta"] for f in booking_anterior)
    profit_periodo = sum(f["profit"] for f in booking_periodo)
    profit_anterior = sum(f["profit"] for f in booking_anterior)

    kpis = {
        "cotizaciones": len(cot_periodo), "cotizaciones_delta": delta_pct(len(cot_periodo), len(cot_anterior)),
        "cotizaciones_anterior": len(cot_anterior),
        "ganadas": len(ganadas_periodo), "ganadas_delta": delta_pct(len(ganadas_periodo), len(ganadas_anterior)),
        "ganadas_anterior": len(ganadas_anterior),
        "perdidas": len(perdidas_periodo), "perdidas_delta": delta_pct(len(perdidas_periodo), len(perdidas_anterior)),
        "perdidas_anterior": len(perdidas_anterior),
        # Desglose: cuántas de las ganadas/perdidas del periodo se CREARON en
        # el periodo y cuántas antes — explica por qué "perdidas" puede ser
        # mayor que "creadas" (se cuentan por cuándo se marcaron).
        "ganadas_creadas_periodo": sum(1 for f in ganadas_periodo if fecha_inicio <= f["d"] <= fecha_fin),
        "perdidas_creadas_periodo": sum(1 for f in perdidas_periodo if fecha_inicio <= f["d"] <= fecha_fin),
        "bookings": len(booking_periodo), "bookings_delta": delta_pct(len(booking_periodo), len(booking_anterior)),
        "bookings_anterior": len(booking_anterior),
        "venta": venta_periodo, "venta_delta": delta_pct(venta_periodo, venta_anterior), "venta_anterior": venta_anterior,
        "profit": profit_periodo, "profit_delta": delta_pct(profit_periodo, profit_anterior), "profit_anterior": profit_anterior,
        "clientes_nuevos": len(clientes_nuevos_periodo),
        "clientes_nuevos_delta": delta_pct(len(clientes_nuevos_periodo), len(clientes_nuevos_anterior)),
        "clientes_nuevos_anterior": len(clientes_nuevos_anterior),
        "customer_facing_visit": cfv_periodo, "customer_facing_visit_delta": delta_pct(cfv_periodo, cfv_anterior),
        "customer_facing_visit_anterior": cfv_anterior,
        "virtual_meeting": vm_periodo, "virtual_meeting_delta": delta_pct(vm_periodo, vm_anterior),
        "virtual_meeting_anterior": vm_anterior,
        "calls": calls_periodo, "calls_delta": delta_pct(calls_periodo, calls_anterior), "calls_anterior": calls_anterior,
        "tareas_por_aprobar": pend_periodo, "tareas_por_aprobar_delta": delta_pct(pend_periodo, pend_anterior),
        "tareas_por_aprobar_anterior": pend_anterior,
    }

    dias = [fecha_inicio + timedelta(days=i) for i in range((fecha_fin - fecha_inicio).days + 1)]
    profit_por_dia, cot_por_dia = {}, {}
    for f in booking_periodo:
        profit_por_dia[f["d"]] = profit_por_dia.get(f["d"], 0) + f["profit"]
    for f in cot_periodo:
        cot_por_dia[f["d"]] = cot_por_dia.get(f["d"], 0) + 1
    serie = [{"fecha": d.strftime("%d/%m"), "profit": round(profit_por_dia.get(d, 0)), "cotizaciones": cot_por_dia.get(d, 0)} for d in dias]

    resumen_vendedor = {}
    for f in booking_periodo:
        key = normalizar(f["vendedor"])
        fila = resumen_vendedor.setdefault(
            key, {"nombre": f["vendedor"], "plaza": f["plaza"], "bookings": 0, "venta": 0.0, "profit": 0.0,
                  "cotizaciones": 0, "presupuesto": 0.0, "clientes_nuevos": 0,
                  "customer_facing_visit": 0, "virtual_meeting": 0}
        )
        fila["bookings"] += 1
        fila["venta"] += f["venta"]
        fila["profit"] += f["profit"]

    # Presupuesto y Clientes nuevos por vendedor: solo tienen sentido para un
    # mes calendario completo (el Scorecard de Resultados), pero se calculan
    # aquí también para "hoy"/"semana" sin costo extra relevante.
    mes_periodo = fecha_inicio.strftime("%Y-%m")
    presupuesto_mes_vendedor = {}
    for r in db_presupuesto_vendedor:
        if r["mes"] != mes_periodo:
            continue
        clave = normalizar(r["vendedor"])
        presupuesto_mes_vendedor[clave] = presupuesto_mes_vendedor.get(clave, 0.0) + float(r["presupuesto"])
    for key, monto in presupuesto_mes_vendedor.items():
        cat = next((c for c in vendedores_catalogo if normalizar(c["vendedor"]) == key), None)
        plaza = cat["plaza"] if cat else "#N/D"
        if plazas_permitidas is not None and plaza not in plazas_permitidas:
            continue
        if plaza_filtro and plaza != plaza_filtro:
            continue
        if vendedor_filtro_norm and key != vendedor_filtro_norm:
            continue
        fila = resumen_vendedor.setdefault(
            key, {"nombre": cat["vendedor"] if cat else key, "plaza": plaza, "bookings": 0, "venta": 0.0,
                  "profit": 0.0, "cotizaciones": 0, "presupuesto": 0.0, "clientes_nuevos": 0,
                  "customer_facing_visit": 0, "virtual_meeting": 0}
        )
        fila["presupuesto"] = monto

    for f in clientes_nuevos_periodo:
        key = normalizar(f["vendedor"])
        if key not in resumen_vendedor:
            plaza = plaza_por_vendedor.get(key, "#N/D")
            resumen_vendedor[key] = {
                "nombre": f["vendedor"], "plaza": plaza, "bookings": 0, "venta": 0.0, "profit": 0.0,
                "cotizaciones": 0, "presupuesto": 0.0, "clientes_nuevos": 0,
                "customer_facing_visit": 0, "virtual_meeting": 0,
            }
        resumen_vendedor[key]["clientes_nuevos"] += 1

    tareas_desarrollador = []
    for f in tareas_periodo:
        key = normalizar(f["vendedor"])
        # Tareas creadas por un desarrollador (catalogado como tal y no como
        # vendedor) van a su fila de "Actividad por desarrollador" — se
        # agregan más abajo, una vez armado resumen_desarrollador.
        if key in plaza_por_desarrollador and key not in plaza_por_vendedor:
            tareas_desarrollador.append(f)
            continue
        if key not in resumen_vendedor:
            plaza = plaza_por_vendedor.get(key) or f.get("plaza", "#N/D")
            resumen_vendedor[key] = {
                "nombre": f["vendedor"], "plaza": plaza, "bookings": 0, "venta": 0.0, "profit": 0.0,
                "cotizaciones": 0, "presupuesto": 0.0, "clientes_nuevos": 0,
                "customer_facing_visit": 0, "virtual_meeting": 0,
            }
        if f["actividad"] == normalizar("CUSTOMER FACING VISIT"):
            resumen_vendedor[key]["customer_facing_visit"] += 1
        elif f["actividad"] == normalizar("VIRTUAL MEETING"):
            resumen_vendedor[key]["virtual_meeting"] += 1

    # Actividad por desarrollador: mismo patrón que Comisiones — se agrupa
    # por reporte_bookings.ejecutivo (no por vendedor). El permiso de plaza
    # ya se aplicó arriba usando la plaza del VENDEDOR (regla existente en
    # Comisiones: el desarrollador no basta para decidir visibilidad), así
    # que aquí solo agrupamos lo que ya pasó ese filtro.
    resumen_desarrollador = {}
    for f in booking_periodo:
        if not f["ejecutivo"]:
            continue
        key = normalizar(f["ejecutivo"])
        # Si ese nombre está catalogado como vendedor (Catálogos → Vendedores)
        # y NO como desarrollador, su actividad va a "Actividad por usuario",
        # no a "Actividad por desarrollador" — evita filas fantasma cuando el
        # campo "ejecutivo" de un booking trae por error el nombre de un
        # vendedor (caso real: MERCEDES PICON, vendedora, aparecía como
        # desarrolladora por 149 bookings con ese dato).
        if key not in plaza_por_desarrollador and key in plaza_por_vendedor:
            fila = resumen_vendedor.setdefault(key, {
                "nombre": f["ejecutivo"], "plaza": plaza_por_vendedor.get(key, "#N/D"), "bookings": 0, "venta": 0.0,
                "profit": 0.0, "cotizaciones": 0, "presupuesto": 0.0, "clientes_nuevos": 0,
                "customer_facing_visit": 0, "virtual_meeting": 0,
            })
            fila["bookings"] += 1
            fila["venta"] += f["venta"]
            fila["profit"] += f["profit"]
            continue
        fila = resumen_desarrollador.setdefault(key, {"nombre": f["ejecutivo"], "plaza": f["plaza_desarrollador"], "bookings": 0, "venta": 0.0, "profit": 0.0, "cotizaciones": 0})
        fila["bookings"] += 1
        fila["venta"] += f["venta"]
        fila["profit"] += f["profit"]
    for f in tareas_desarrollador:
        key = normalizar(f["vendedor"])
        fila = resumen_desarrollador.setdefault(key, {
            "nombre": f["vendedor"], "plaza": plaza_por_desarrollador.get(key, "#N/D"),
            "bookings": 0, "venta": 0.0, "profit": 0.0, "cotizaciones": 0,
        })
        fila.setdefault("customer_facing_visit", 0)
        fila.setdefault("virtual_meeting", 0)
        if f["actividad"] == normalizar("CUSTOMER FACING VISIT"):
            fila["customer_facing_visit"] += 1
        elif f["actividad"] == normalizar("VIRTUAL MEETING"):
            fila["virtual_meeting"] += 1

    # Las cotizaciones se cruzan por nombre contra quien ya aparece en Vendedor
    # o en Desarrollador (para no duplicar a la misma persona en las dos
    # tablas); solo si no coincide con ninguna de las dos cae como fila
    # aparte en Vendedor, para que su actividad no quede invisible.
    cot_por_identidad = {}
    for f in cot_periodo:
        # Antes, una cotización sin firma capturada NI creador identificado
        # (sesión vieja sin usuario_id — ver sesion_activa) se saltaba por
        # completo aquí: contaba en "Cotizaciones creadas" pero desaparecía
        # de este desglose, así que la suma nunca cuadraba con el total.
        # Ahora esas caen en un bucket "#N/D" visible en vez de perderse.
        clave = f["identidad"] or "#N/D"
        nombre = f["identidad_mostrar"] or "Sin creador registrado"
        cot_por_identidad.setdefault(clave, {"nombre": nombre, "n": 0})
        cot_por_identidad[clave]["n"] += 1
    for key, datos in cot_por_identidad.items():
        if key in resumen_vendedor:
            resumen_vendedor[key]["cotizaciones"] = datos["n"]
        elif key in resumen_desarrollador:
            resumen_desarrollador[key]["cotizaciones"] = datos["n"]
        elif key in plaza_por_desarrollador:
            # Sin bookings todavía, pero está dado de alta en el catálogo de
            # Desarrolladores (p.ej. un asistente que solo crea cotizaciones):
            # que aparezca ahí, no en Vendedor.
            resumen_desarrollador[key] = {
                "nombre": datos["nombre"], "plaza": plaza_por_desarrollador[key],
                "bookings": 0, "venta": 0.0, "profit": 0.0, "cotizaciones": datos["n"],
            }
        else:
            resumen_vendedor[key] = {
                "nombre": datos["nombre"], "plaza": "—", "bookings": 0, "venta": 0.0, "profit": 0.0,
                "cotizaciones": datos["n"], "presupuesto": 0.0, "clientes_nuevos": 0,
            }

    ranking = sorted(resumen_vendedor.values(), key=lambda r: (-r["profit"], -r["cotizaciones"]))
    ranking_desarrolladores = sorted(resumen_desarrollador.values(), key=lambda r: (-r["profit"], -r["cotizaciones"]))

    # Cuando se filtra por un vendedor o desarrollador puntual, las tablas
    # de "Actividad por usuario/desarrollador" deben mostrar solo a esa
    # persona — no a terceros que aparecen ahí nada más porque compartieron
    # algún booking con ella (p. ej. filtrar por un desarrollador dejaba ver
    # en "Actividad por usuario" a todos los vendedores de sus bookings, en
    # vez de mostrar solo la información de la persona elegida).
    if vendedor_filtro_norm:
        ranking = [r for r in ranking if normalizar(r["nombre"]) == vendedor_filtro_norm]
        if not desarrollador_filtro_norm:
            ranking_desarrolladores = []
    if desarrollador_filtro_norm:
        ranking_desarrolladores = [r for r in ranking_desarrolladores if normalizar(r["nombre"]) == desarrollador_filtro_norm]
        if not vendedor_filtro_norm:
            ranking = []
    # Vendedores/Desarrolladores permitidos (Sales Support / Team Leader): a
    # diferencia del filtro de arriba (una sola persona a la vez, vacía la
    # otra tabla), aquí se puede tener un grupo de varias personas en cada
    # tabla al mismo tiempo — solo se recorta cada tabla a su propia lista.
    if vendedores_permitidos_norm is not None:
        ranking = [r for r in ranking if normalizar(r["nombre"]) in vendedores_permitidos_norm]
    if desarrolladores_permitidos_norm is not None:
        ranking_desarrolladores = [r for r in ranking_desarrolladores if normalizar(r["nombre"]) in desarrolladores_permitidos_norm]

    por_vencer, vencidas = [], []
    for f in filas_cot:
        fv = f["fecha_vencimiento"]
        if fv is None or f["ganada_desde"] is not None or f["perdida_desde"] is not None:
            continue
        if fv < hoy:
            vencidas.append(f)
        elif fv <= hoy + timedelta(days=14):
            por_vencer.append({**f, "dias": (fv - hoy).days})
    por_vencer.sort(key=lambda f: f["fecha_vencimiento"])
    vencidas.sort(key=lambda f: f["fecha_vencimiento"])

    # Cotizaciones del periodo agrupadas por identidad (vendedor o
    # desarrollador que la creó) — para el popup que abre el chip
    # "Cotizaciones" de las tablas de Actividad, sin tener que ir a dar
    # clic en Cotizaciones y armar el filtro a mano.
    cotizaciones_por_identidad = {}
    for f in cot_periodo:
        if f["ganada_desde"] is not None:
            estatus_cot = "ganada"
        elif f["perdida_desde"] is not None:
            estatus_cot = "perdida"
        elif f["fecha_vencimiento"] is not None and f["fecha_vencimiento"] < hoy:
            estatus_cot = "vencido"
        else:
            estatus_cot = "vigente"
        cotizaciones_por_identidad.setdefault(f["identidad"] or "#N/D", []).append({
            "id": f["id"], "id_cotizacion": f["id_cotizacion"], "cliente": f["cliente"],
            "nombre_cotizacion": f["nombre_cotizacion"],
            "fecha_creacion": f["d"].isoformat() if f["d"] else "",
            "fecha_vencimiento": f["fecha_vencimiento"].isoformat() if f["fecha_vencimiento"] else "",
            "estatus": estatus_cot,
        })
    for lista in cotizaciones_por_identidad.values():
        lista.sort(key=lambda c: c["fecha_creacion"], reverse=True)

    todas_las_plazas = {p for p in plaza_por_vendedor.values() if p}
    plazas_opciones = sorted(todas_las_plazas if plazas_permitidas is None else todas_las_plazas & plazas_permitidas)
    vendedores_opciones = sorted({
        r["vendedor"] for r in vendedores_catalogo
        if r["vendedor"] and (plazas_permitidas is None or r["plaza"] in plazas_permitidas)
        and (not plaza_filtro or r["plaza"] == plaza_filtro)
        and (vendedores_permitidos_norm is None or normalizar(r["vendedor"]) in vendedores_permitidos_norm)
    })
    # + personas fuera del catálogo con actividad visible para este usuario
    # (p.ej. Sales Support como Claudia Castro): sin esto nadie podía
    # elegirlas en el filtro aunque sus cotizaciones sí se contaran.
    en_catalogo = {normalizar(r["vendedor"]) for r in vendedores_catalogo if r["vendedor"]} | {
        normalizar(r["desarrollador"]) for r in desarrolladores_catalogo if r["desarrollador"]
    }
    extras = sorted({
        nombre for clave, nombre in identidades_con_actividad.items()
        if clave and clave not in en_catalogo and nombre and nombre != "#N/D"
        and vendedores_permitidos_norm is None
    })
    vendedores_opciones = vendedores_opciones + [n for n in extras if n not in vendedores_opciones]
    desarrolladores_opciones = sorted({
        r["desarrollador"] for r in desarrolladores_catalogo
        if r["desarrollador"] and (plazas_permitidas is None or r["plaza"] in plazas_permitidas)
        and (not plaza_filtro or r["plaza"] == plaza_filtro)
        and (desarrolladores_permitidos_norm is None or normalizar(r["desarrollador"]) in desarrolladores_permitidos_norm)
    })

    return {
        "kpis": kpis,
        "serie": serie,
        # Sin límite: antes se cortaba a los primeros 12 por profit, lo que
        # escondía a quien solo tiene cotizaciones sin bookings todavía
        # (profit $0) — la suma de la columna Cotizaciones nunca cuadraba
        # con el KPI "Cotizaciones creadas" de arriba.
        "ranking": ranking,
        "resumen_vendedor": resumen_vendedor,
        "ranking_desarrolladores": ranking_desarrolladores,
        "por_vencer": por_vencer[:8],
        "vencidas": vencidas[:8],
        "clientes_nuevos_detalle": clientes_nuevos_detalle,
        "plazas_opciones": plazas_opciones,
        "vendedores_opciones": vendedores_opciones,
        "desarrolladores_opciones": desarrolladores_opciones,
        "fecha_inicio_larga": fecha_larga_es(fecha_inicio),
        "fecha_fin_larga": fecha_larga_es(fecha_fin),
        "fecha_inicio_anterior_larga": fecha_larga_es(fecha_inicio_anterior),
        "fecha_fin_anterior_larga": fecha_larga_es(fecha_fin_anterior),
        "etiqueta_anterior": ETIQUETA_PERIODO_ANTERIOR.get(periodo, "el periodo anterior"),
    }


def obtener_lineas_cotizacion_crm(cotizacion_id):
    db = get_db()
    filas = db.execute("""
        SELECT lp.producto_id, lp.producto_texto, p.nombre AS producto_nombre, lp.cantidad, lp.precio_unitario,
               lp.moneda, lp.causa_impuesto, lp.impuesto, lp.observaciones
        FROM crm_cotizacion_productos lp
        LEFT JOIN crm_tipos_ingreso_egreso p ON p.id = lp.producto_id
        WHERE lp.cotizacion_id = %s
        ORDER BY lp.orden
    """, (cotizacion_id,)).fetchall()
    db.close()
    return [{
        "producto_id": r["producto_id"],
        "producto_texto": r["producto_texto"],
        "producto_nombre": r["producto_texto"] or r["producto_nombre"] or "",
        "cantidad": float(r["cantidad"]),
        "precio_unitario": float(r["precio_unitario"]),
        "moneda": r["moneda"] or "MXN",
        "causa_impuesto": r["causa_impuesto"],
        "impuesto": float(r["impuesto"] or 0),
        "observaciones": r["observaciones"] or "",
    } for r in filas]


def nombre_desde_correo(correo):
    """Deriva un nombre legible de un correo tipo nombre.apellido@dominio
    ("marielbis.camacaro@av2logistics.com" -> "Marielbis Camacaro"), para
    cuando el creador de una cotización no tiene firma capturada todavía."""
    local = (correo or "").split("@")[0]
    partes = [p for p in re.split(r"[._-]+", local) if p]
    return " ".join(p.capitalize() for p in partes)


FIRMA_DEFAULT = {
    "nombre_firma": "Lic Armando Villanueva Silva",
    "puesto": "Ejecutivo de Cuenta Monterrey",
    "telefono": "+52 81 1778 7250",
    "correo": "avillanueva@av2logistics.com",
}


def calcular_estatus_cotizacion(estatus_guardado, fecha_vencimiento, tiene_bookings, hoy=None):
    """El estatus visible de una cotización combina lo guardado con lo que
    se puede derivar: Ganada gana sobre todo (tiene ≥1 booking aplicado,
    sin importar si ya venció o se había marcado perdida por error);
    Perdida es la única acción manual real (crm_cotizaciones.estatus);
    Vencido/Vigente se calculan comparando fecha_vencimiento con hoy —
    nunca se guardan en la base."""
    if tiene_bookings:
        return "ganada"
    if estatus_guardado == "perdida":
        return "perdida"
    hoy = hoy or datetime.now(TZ_LOCAL).date()
    if fecha_vencimiento and fecha_vencimiento < hoy:
        return "vencido"
    return "vigente"


def agregar_estatus_cotizacion_solicitudes(filas):
    """Le agrega a cada fila de la bandeja de Pricing / Transporte Terrestre
    el estatus real de la cotización de la que salió la solicitud (Vigente,
    Vencido, Ganada o Perdida — calcular_estatus_cotizacion), para que quien
    responde sepa si todavía vale la pena cotizar. None si la solicitud no
    tiene cotización asociada (se creó suelta)."""
    hoy = datetime.now(TZ_LOCAL).date()
    resultado = []
    for f in filas:
        f = dict(f)
        if f.get("cotizacion_id") is None:
            f["cotizacion_estatus_actual"] = None
        else:
            f["cotizacion_estatus_actual"] = calcular_estatus_cotizacion(
                f["cotizacion_estatus"], f["cotizacion_fecha_vencimiento"], f["cotizacion_tiene_booking"], hoy,
            )
        resultado.append(f)
    return resultado


def obtener_bookings_disponibles_cliente(cliente_nombre):
    """Bookings reales (reporte_bookings) del cliente de esta cotización,
    casados por nombre (mismo criterio que 'tiene_booking' en Clientes),
    para el selector "Aplicar a booking" en el detalle. Excluye bookings
    que ya están aplicados a CUALQUIER cotización (la restricción unique
    de crm_cotizacion_bookings.booking_referencia ya lo impediría, esto
    solo evita ofrecerlo de entrada en el selector)."""
    if not cliente_nombre:
        return []
    db = get_db()
    filas = db.execute("""
        SELECT rb.referencia, rb.fecha, rb.venta
        FROM reporte_bookings rb
        WHERE upper(trim(rb.cliente_servicio)) = upper(trim(%s))
          AND NOT EXISTS (SELECT 1 FROM crm_cotizacion_bookings cb WHERE cb.booking_referencia = rb.referencia)
        ORDER BY rb.fecha DESC LIMIT 200
    """, (cliente_nombre,)).fetchall()
    db.close()
    return [
        {"referencia": r["referencia"], "fecha": r["fecha"].strftime("%Y-%m-%d") if r["fecha"] else "",
         "venta": float(r["venta"] or 0)}
        for r in filas if r["referencia"]
    ]


COTIZACION_IDIOMAS = {"es", "en"}
COTIZACION_TEXTOS = {
    "es": {
        "lang": "es",
        "agradecemos": "AGRADECEMOS SU PREFERENCIA",
        "cotizacion_default": "Cotización",
        "referencia": "Referencia",
        "creacion_cotizacion": "Creación de la cotización",
        "vigencia": "Vigencia",
        "creada_por": "Cotización creada por",
        "saludo_1": "Estimado Cliente.",
        "saludo_2": "En atención a su amable solicitud de cotización, le proporcionamos a usted los costos para transporte de su mercancía.",
        "origen": "ORIGEN", "modalidad": "MODALIDAD", "tt": "TT (TIEMPO DE TRASLADO)", "seg_merc": "SEG. MERC.",
        "destino": "DESTINO", "estibable": "ESTIBABLE", "via": "VÍA", "incoterm": "INCOTERM", "hazmat": "HAZ-MAT",
        "si": "Sí", "no": "No",
        "conceptos": "CONCEPTOS", "precio_unitario": "PRECIO UNITARIO", "impuesto_pct": "IMPUESTO %",
        "impuesto": "IMPUESTO", "total": "TOTAL", "observaciones": "OBSERVACIONES",
        "sin_conceptos": "Sin conceptos capturados",
        "sub_total": "Sub total",
        "descripcion_titulo": "DESCRIPCIÓN",
        "shipping_notes_titulo": "SHIPPING NOTES / OBSERVACIONES",
        "notas": [
            "1) El servicio no incluye en origen/destino: trámites aduanales, maniobras, seguros de transporte, "
            "impuestos por exportación/importación, cualquier otro gasto por cuenta y/o cualquier otro concepto no "
            "mencionado expresamente en la presente.",
            "2) Las tarifas no deberán ser aplicadas a ninguna carga que requiera un equipo o manejo especial, a "
            "menos que sea especificado.",
            "3) La Carga peligrosa, con sobrepeso o residuos peligrosos está sujeta a la aprobación del "
            "Transportista de Carga antes de ser transportada.",
            "4) Las tarifas están sujetas a la disponibilidad del equipo en origen y destino.",
            "5) Peso máximo autorizado: Nuestras tarifas están sujetas a la legislación vigente en cada país sobre "
            "las normas de pesos y dimensiones.",
            "6) Los días libres de demoras de contenedor en Importación inician al término de la operación de "
            "descarga del buque: la cantidad de estos días libres revisarlos directamente con su ejecutivo "
            "comercial. Costo por demoras USD 160 por día +iva.",
            "7) Servicio sujeto a disponibilidad de espacio y equipo al momento de la reservación.",
            "8) El BAF es fluctuante (V.A.T.O.S.), sujeto a cambios sin previo aviso.",
            "9) Acondicionamiento de equipo en caso de solicitarlo USD $150/cntr (food grade ctr).+iva",
            "10) Si la presente cotización es aceptada, solicite su Orden de Servicio y envíela completada y "
            "firmada vía fax o email a su ejecutivo de cuenta.",
            "11) Considere que FCL cargue y descargue; para LCL/LTL/FTL considere 2 horas para cargar y descargar, "
            "luego una hora adicional será un cargo de $150 usd cada hora.",
            "* Los tiempos y frecuencias de tránsito corresponden a un servicio de línea regular, sin embargo "
            "estos pueden cambiar debido a fuerza mayor sin previo aviso.",
            "** La validez de la cotización puede cambiar en cualquier momento debido a cambios en el esquema de "
            "costos.",
        ],
        "pregunta_firma": "¿Tienes alguna pregunta? Ponte en contacto conmigo",
        "correo": "Correo", "tel": "Tel",
        "pie_terminos": "El cliente acepta que las operaciones llevadas a cabo por AV2 Logistics están sujetas, en orden de prelación al contrato de prestación de servicios (si lo hubiere), a los términos y condiciones de AV2 Logistics, a los documentos de transporte emitidos para los embarques y a las Standard Trading Conditions (STC) elaboradas y publicadas por la Asociación Mexicana de Agentes de Carga, A.C. (AMACARGA) y que en todo momento podrá consultar a través del enlace siguiente",
        "volver": "Volver", "imprimir": "Imprimir", "descargar_pdf": "Descargar PDF",
        "pricing_titulo": "RESPUESTA DE PRICING", "pricing_respondido_por": "Respondido por",
        "incluir_pricing_label": "Incluir respuesta de Pricing",
    },
    "en": {
        "lang": "en",
        "agradecemos": "THANK YOU FOR YOUR PREFERENCE",
        "cotizacion_default": "Quotation",
        "referencia": "Reference",
        "creacion_cotizacion": "Quotation date",
        "vigencia": "Validity",
        "creada_por": "Quotation created by",
        "saludo_1": "Dear Customer,",
        "saludo_2": "In response to your kind quotation request, we provide you with the costs for the transportation of your goods.",
        "origen": "ORIGIN", "modalidad": "SERVICE TYPE", "tt": "TT (TRANSIT TIME)", "seg_merc": "CARGO INS.",
        "destino": "DESTINATION", "estibable": "STACKABLE", "via": "MODE OF TRANSPORT", "incoterm": "INCOTERM",
        "hazmat": "HAZ-MAT", "si": "Yes", "no": "No",
        "conceptos": "CHARGES", "precio_unitario": "UNIT PRICE", "impuesto_pct": "TAX %",
        "impuesto": "TAX", "total": "TOTAL", "observaciones": "REMARKS",
        "sin_conceptos": "No items captured",
        "sub_total": "Subtotal",
        "descripcion_titulo": "DESCRIPTION",
        "shipping_notes_titulo": "SHIPPING NOTES / REMARKS",
        "notas": [
            "1) The service does not include at origin/destination: customs clearance procedures, handling, cargo "
            "insurance, export/import duties, any other expense payable by the customer and/or any other item not "
            "expressly mentioned herein.",
            "2) Rates shall not apply to any cargo requiring special equipment or handling, unless specified.",
            "3) Hazardous, overweight, or hazardous-waste cargo is subject to the Carrier's approval before being "
            "transported.",
            "4) Rates are subject to equipment availability at origin and destination.",
            "5) Maximum authorized weight: Our rates are subject to each country's current legislation on weight "
            "and dimension regulations.",
            "6) Free container demurrage days on Import begin once the vessel discharge operation is completed: "
            "please check the number of free days directly with your account executive. Demurrage cost USD 160 "
            "per day + VAT.",
            "7) Service subject to space and equipment availability at the time of booking.",
            "8) The BAF is fluctuating (V.A.T.O.S.), subject to change without prior notice.",
            "9) Equipment conditioning, if requested, USD $150/cntr (food grade ctr). + VAT",
            "10) If this quotation is accepted, please request your Service Order and send it completed and "
            "signed via fax or email to your account executive.",
            "11) Please note that FCL loading/unloading is included; for LCL/LTL/FTL please allow 2 hours for "
            "loading and unloading — any additional hour will be charged at $150 USD per hour.",
            "* Transit times and frequencies correspond to a regular line service; however, they may change due "
            "to force majeure without prior notice.",
            "** The validity of this quotation may change at any time due to changes in the cost structure.",
        ],
        "pregunta_firma": "Do you have any questions? Get in touch with me",
        "correo": "Email", "tel": "Tel",
        "pie_terminos": "The client accepts that the operations carried out by AV2 Logistics are subject, in order of precedence, to the service agreement (if any), to the terms and conditions of AV2 Logistics, to the transport documents issued for the shipments, and to the Standard Trading Conditions (STC) prepared and published by the Asociación Mexicana de Agentes de Carga, A.C. (AMACARGA), which may be consulted at any time at the following link",
        "volver": "Back", "imprimir": "Print", "descargar_pdf": "Download PDF",
        "pricing_titulo": "PRICING RESPONSE", "pricing_respondido_por": "Answered by",
        "incluir_pricing_label": "Include Pricing response",
    },
}


def construir_documento_cotizacion_crm(cotizacion_id):
    """Junta toda la información de una cotización (cliente/prospecto,
    contacto, catálogos resueltos, líneas de producto con su total) para
    la vista imprimible."""
    db = get_db()
    fila = db.execute("""
        SELECT co.*, ac.razon_social AS cliente_nombre, ac.vendedor AS cliente_vendedor,
               ct.nombre AS contacto_nombre, ct.apellido AS contacto_apellido,
               ct.telefono AS contacto_telefono, ct.correo AS contacto_correo,
               i.nombre AS incoterm, m.nombre AS modalidad,
               f.nombre_firma, f.puesto AS firma_puesto, f.telefono AS firma_telefono, f.correo AS firma_correo,
               cu.email AS creador_correo, mp.nombre AS motivo_perdida_nombre,
               crp.vendedor_asociado AS creador_vendedor_asociado, crp.desarrollador_asociado AS creador_desarrollador_asociado
        FROM crm_cotizaciones co
        LEFT JOIN asignacion_de_clientes ac ON ac.folio = co.cliente_folio
        LEFT JOIN crm_contactos ct ON ct.id = co.contacto_id
        LEFT JOIN crm_incoterms i ON i.id = co.incoterm_id
        LEFT JOIN crm_modalidades m ON m.id = co.modalidad_id
        LEFT JOIN crm_firmas f ON f.user_id = co.creado_por_user_id
        LEFT JOIN auth.users cu ON cu.id = co.creado_por_user_id
        LEFT JOIN crm_motivos_perdida mp ON mp.id = co.motivo_perdida_id
        LEFT JOIN app_user_permissions crp ON crp.user_id = co.creado_por_user_id
        WHERE co.id = %s
    """, (cotizacion_id,)).fetchone()
    if fila is None:
        db.close()
        return None
    if not usuario_puede_ver_cotizacion(db, fila["cliente_folio"], cotizacion_id):
        db.close()
        return None

    bookings_aplicados = db.execute("""
        SELECT cb.booking_referencia AS referencia, cb.aplicado_en, rb.fecha, rb.venta
        FROM crm_cotizacion_bookings cb
        LEFT JOIN reporte_bookings rb ON rb.referencia = cb.booking_referencia
        WHERE cb.cotizacion_id = %s ORDER BY cb.aplicado_en
    """, (cotizacion_id,)).fetchall()
    motivos_perdida = db.execute("SELECT id, nombre FROM crm_motivos_perdida ORDER BY nombre").fetchall()
    solicitudes_maritimo_raw = db.execute("""
        SELECT
            s.id, s.referencia, s.tipo_embarque, s.estado, s.fecha_creacion, s.creado_por,
            s.creado_en AS solicitud_en, s.visto_por_vendedor_en,
            s.respuesta_pricing, s.respondido_por, s.respondido_en,
            r.ultima_respuesta_en
        FROM crm_solicitudes_maritimo_aereo s
        LEFT JOIN LATERAL (
            SELECT max(creado_en) AS ultima_respuesta_en
            FROM crm_solicitudes_pricing_respuestas
            WHERE solicitud_id = s.id
        ) r ON true
        WHERE s.cotizacion_id = %s
        ORDER BY s.creado_en DESC
    """, (cotizacion_id,)).fetchall()
    db.close()

    solicitudes_maritimo = []
    for s in solicitudes_maritimo_raw:
        s = dict(s)
        s["fecha_entrega"] = s["ultima_respuesta_en"]
        s["diferencia"] = (
            formatear_duracion(s["ultima_respuesta_en"] - s["solicitud_en"])
            if s["ultima_respuesta_en"] else None
        )
        s["es_nuevo"] = bool(
            s["ultima_respuesta_en"]
            and (not s["visto_por_vendedor_en"] or s["visto_por_vendedor_en"] < s["ultima_respuesta_en"])
        )
        solicitudes_maritimo.append(s)

    # Respuesta de Pricing por solicitud (Marítimo/Aéreo): opcional, para
    # cuando el vendedor quiere incluir en la cotización que le manda al
    # cliente la respuesta que le dio el equipo de Pricing (tarifa/
    # condiciones), en vez de tener que copiarla a mano.
    pricing_respuestas = [
        {
            "referencia": s["referencia"],
            "tipo_embarque": s["tipo_embarque"] or "",
            "respuesta": s["respuesta_pricing"],
            "respondido_por": nombre_desde_correo(s["respondido_por"]) or s["respondido_por"] or "",
            "respondido_en": s["respondido_en"],
        }
        for s in solicitudes_maritimo if s["respuesta_pricing"]
    ]

    db = get_db()
    solicitudes_transporte_terrestre_raw = db.execute("""
        SELECT
            s.id, s.referencia, s.tipo_embarque, s.estado, s.fecha_creacion, s.creado_por,
            s.creado_en AS solicitud_en, s.visto_por_vendedor_en,
            s.respuesta_transporte_terrestre, s.respondido_por, s.respondido_en,
            r.ultima_respuesta_en
        FROM crm_solicitudes_transporte_terrestre s
        LEFT JOIN LATERAL (
            SELECT max(creado_en) AS ultima_respuesta_en
            FROM crm_solicitudes_transporte_terrestre_respuestas
            WHERE solicitud_id = s.id
        ) r ON true
        WHERE s.cotizacion_id = %s
        ORDER BY s.creado_en DESC
    """, (cotizacion_id,)).fetchall()
    db.close()

    solicitudes_transporte_terrestre = []
    for s in solicitudes_transporte_terrestre_raw:
        s = dict(s)
        s["fecha_entrega"] = s["ultima_respuesta_en"]
        s["diferencia"] = (
            formatear_duracion(s["ultima_respuesta_en"] - s["solicitud_en"])
            if s["ultima_respuesta_en"] else None
        )
        s["es_nuevo"] = bool(
            s["ultima_respuesta_en"]
            and (not s["visto_por_vendedor_en"] or s["visto_por_vendedor_en"] < s["ultima_respuesta_en"])
        )
        solicitudes_transporte_terrestre.append(s)

    # Igual que pricing_respuestas, pero para las respuestas de Transporte
    # Terrestre Internacional.
    transporte_terrestre_respuestas = [
        {
            "referencia": s["referencia"],
            "tipo_embarque": s["tipo_embarque"] or "",
            "respuesta": s["respuesta_transporte_terrestre"],
            "respondido_por": nombre_desde_correo(s["respondido_por"]) or s["respondido_por"] or "",
            "respondido_en": s["respondido_en"],
        }
        for s in solicitudes_transporte_terrestre if s["respuesta_transporte_terrestre"]
    ]

    db = get_db()
    solicitudes_transporte_nacional_raw = db.execute("""
        SELECT
            s.id, s.referencia, s.tipo_servicio, s.estado, s.creado_por,
            s.creado_en AS solicitud_en, s.visto_por_vendedor_en,
            s.respuesta_transporte_nacional, s.respondido_por, s.respondido_en
        FROM crm_solicitudes_transporte_nacional s
        WHERE s.cotizacion_id = %s
        ORDER BY s.creado_en DESC
    """, (cotizacion_id,)).fetchall()
    archivos_tti_por_solicitud = {}
    for a in db.execute("""
        SELECT a.id, a.solicitud_id, a.nombre_archivo, a.subido_por, a.origen, a.creado_en
        FROM crm_solicitudes_transporte_terrestre_archivos a
        JOIN crm_solicitudes_transporte_terrestre s ON s.id = a.solicitud_id
        WHERE s.cotizacion_id = %s
        ORDER BY a.creado_en
    """, (cotizacion_id,)).fetchall():
        archivos_tti_por_solicitud.setdefault(a["solicitud_id"], []).append({
            "id": a["id"], "nombre": a["nombre_archivo"], "subido_por": a["subido_por"] or "",
            "origen": a["origen"] or "vendedor", "creado_en": a["creado_en"],
            "es_imagen": a["nombre_archivo"].lower().endswith((".png", ".jpg", ".jpeg")),
        })
    archivos_tn_por_solicitud = {}
    for a in db.execute("""
        SELECT a.id, a.solicitud_id, a.nombre_archivo, a.subido_por, a.origen, a.creado_en
        FROM crm_solicitudes_transporte_nacional_archivos a
        JOIN crm_solicitudes_transporte_nacional s ON s.id = a.solicitud_id
        WHERE s.cotizacion_id = %s
        ORDER BY a.creado_en
    """, (cotizacion_id,)).fetchall():
        archivos_tn_por_solicitud.setdefault(a["solicitud_id"], []).append({
            "id": a["id"], "nombre": a["nombre_archivo"], "subido_por": a["subido_por"] or "",
            "origen": a["origen"] or "vendedor", "creado_en": a["creado_en"],
            "es_imagen": a["nombre_archivo"].lower().endswith((".png", ".jpg", ".jpeg")),
        })
    # Historial completo de respuestas (Pricing y retroalimentación del
    # vendedor) para mostrarlo en la ventana de cada solicitud.
    respuestas_por_solicitud = {"tti": {}, "tn": {}}
    for clave, tabla, tabla_s in (
        ("tti", "crm_solicitudes_transporte_terrestre_respuestas", "crm_solicitudes_transporte_terrestre"),
        ("tn", "crm_solicitudes_transporte_nacional_respuestas", "crm_solicitudes_transporte_nacional"),
    ):
        for r in db.execute(f"""
            SELECT r.solicitud_id, r.respuesta, r.respondido_por, r.creado_en
            FROM {tabla} r JOIN {tabla_s} s ON s.id = r.solicitud_id
            WHERE s.cotizacion_id = %s AND coalesce(r.respuesta, '') <> ''
            ORDER BY r.creado_en DESC
        """, (cotizacion_id,)).fetchall():
            respuestas_por_solicitud[clave].setdefault(r["solicitud_id"], []).append({
                "respuesta": r["respuesta"], "respondido_por": r["respondido_por"] or "", "creado_en": r["creado_en"],
            })
    db.close()

    solicitudes_transporte_nacional = []
    for s in solicitudes_transporte_nacional_raw:
        s = dict(s)
        ultima_respuesta_en = s["respondido_en"]
        s["fecha_entrega"] = ultima_respuesta_en
        s["diferencia"] = (
            formatear_duracion(ultima_respuesta_en - s["solicitud_en"]) if ultima_respuesta_en else None
        )
        s["es_nuevo"] = bool(
            ultima_respuesta_en
            and (not s["visto_por_vendedor_en"] or s["visto_por_vendedor_en"] < ultima_respuesta_en)
        )
        solicitudes_transporte_nacional.append(s)

    # Igual que pricing_respuestas, pero para las respuestas de Transporte
    # Nacional.
    transporte_nacional_respuestas = [
        {
            "referencia": s["referencia"],
            "tipo_servicio": s["tipo_servicio"] or "",
            "respuesta": s["respuesta_transporte_nacional"],
            "respondido_por": nombre_desde_correo(s["respondido_por"]) or s["respondido_por"] or "",
            "respondido_en": s["respondido_en"],
        }
        for s in solicitudes_transporte_nacional if s["respuesta_transporte_nacional"]
    ]

    # El nombre de quien creó la cotización manda sobre el vendedor asignado
    # al cliente — mismo orden de prioridad que el resto del CRM (Inicio,
    # Resultados, Cotizaciones): primero el vendedor/desarrollador asociado
    # a su cuenta (Catálogos → Visualización de Plazas), después la firma
    # capturada, y solo si no hay nada de eso, un nombre derivado del correo
    # de login (p.ej. "marielbis.camacaro@..." → "Marielbis Camacaro"). Antes
    # se saltaba directo de la firma al correo, así que a alguien con
    # vendedor_asociado configurado (p.ej. ventas4@... → "Ivan Durand") le
    # salía el nombre del correo/login en la cotización en vez del suyo. Solo
    # cae al vendedor del cliente en cotizaciones viejas, de antes de que
    # existiera creado_por_user_id.
    nombre_creador = (
        fila["creador_vendedor_asociado"] or fila["creador_desarrollador_asociado"]
        or quitar_titulo(fila["nombre_firma"]) or nombre_desde_correo(fila["creador_correo"])
    )

    if fila["cliente_folio"] is not None:
        cliente_nombre = fila["cliente_nombre"] or "#N/D"
    else:
        cliente_nombre = fila["cliente_prospecto"] or "Prospecto"
    vendedor = nombre_creador or (fila["cliente_vendedor"] or "") if fila["cliente_folio"] is not None else nombre_creador

    estatus = calcular_estatus_cotizacion(fila["estatus"], fila["fecha_vencimiento"], bool(bookings_aplicados))
    # Se puede seguir aplicando más bookings a una cotización ya Ganada
    # (varios embarques de un mismo cliente cuentan para la misma
    # cotización); solo se bloquea si está Perdida.
    bookings_disponibles = [] if estatus == "perdida" else obtener_bookings_disponibles_cliente(cliente_nombre)

    lineas_crudas = obtener_lineas_cotizacion_crm(cotizacion_id)
    lineas = []
    totales_por_moneda = {}
    for l in lineas_crudas:
        subtotal = l["cantidad"] * l["precio_unitario"]
        impuesto_monto = subtotal * (l["impuesto"] / 100) if l["causa_impuesto"] else 0
        lineas.append({
            "descripcion": l["producto_nombre"],
            "cantidad": l["cantidad"],
            "precio_unitario": l["precio_unitario"],
            "impuesto_pct": l["impuesto"] if l["causa_impuesto"] else 0,
            "impuesto": impuesto_monto,
            "total": subtotal + impuesto_monto,
            "moneda": l["moneda"],
            "observaciones": l["observaciones"],
        })
        t = totales_por_moneda.setdefault(l["moneda"], {"subtotal": 0.0, "impuesto": 0.0})
        t["subtotal"] += subtotal
        t["impuesto"] += impuesto_monto
    totales_moneda = [
        {"moneda": moneda, "subtotal": datos["subtotal"], "impuesto": datos["impuesto"],
         "total": datos["subtotal"] + datos["impuesto"]}
        for moneda, datos in sorted(totales_por_moneda.items())
    ]

    return {
        "id_cotizacion": fila["id_cotizacion"],
        "nombre_cotizacion": fila["nombre_cotizacion"] or "",
        "mostrar_columna_impuesto": fila["mostrar_columna_impuesto"],
        "mostrar_totales": fila["mostrar_totales"],
        "fecha_creacion": fila["fecha_creacion"],
        "fecha_vencimiento": fila["fecha_vencimiento"],
        "fecha_creacion_larga": fecha_larga_es(fila["fecha_creacion"]),
        "fecha_vencimiento_larga": fecha_larga_es(fila["fecha_vencimiento"]),
        "creado_en": fila["creado_en"],
        "cliente_nombre": cliente_nombre,
        "vendedor": vendedor,
        "contacto_nombre": f"{fila['contacto_nombre']} {fila['contacto_apellido'] or ''}".strip() if fila["contacto_id"] else "",
        "contacto_telefono": fila["contacto_telefono"] or "",
        "contacto_correo": fila["contacto_correo"] or "",
        "origen": fila["origen"] or "",
        "destino": fila["destino"] or "",
        "hazmat": fila["hazmat"],
        "incoterm": fila["incoterm"] or "",
        "modalidad": fila["modalidad"] or "",
        "estibable": fila["estibable"],
        "tiempo_traslado": fila["tiempo_traslado"] or "",
        "via": fila["via"] or "",
        "seguro_mercancia": fila["seguro_mercancia"],
        "descripcion": fila["descripcion"] or "",
        "lineas": lineas,
        "totales_moneda": totales_moneda,
        # Puesto y teléfono solo se muestran si la persona los capturó en su
        # firma (Catálogos → Firmas de Cotización): no se inventan. El correo
        # sí cae al correo real de login del creador si no capturó uno propio.
        # Si la cotización no tiene creador conocido (de antes de este
        # catálogo), se usa la firma genérica anterior como respaldo.
        "firma_nombre": nombre_creador or FIRMA_DEFAULT["nombre_firma"],
        "firma_puesto": fila["firma_puesto"] or (FIRMA_DEFAULT["puesto"] if not fila["creador_correo"] else ""),
        "firma_telefono": fila["firma_telefono"] or (FIRMA_DEFAULT["telefono"] if not fila["creador_correo"] else ""),
        "firma_correo": fila["firma_correo"] or fila["creador_correo"] or FIRMA_DEFAULT["correo"],
        "estatus": estatus,
        "motivo_perdida_nombre": fila["motivo_perdida_nombre"] or "",
        "comentario_perdida": fila["comentario_perdida"] or "",
        "perdida_en": fila["perdida_en"],
        "bookings_aplicados": [
            {"referencia": b["referencia"],
             "fecha": b["fecha"].strftime("%Y-%m-%d") if b["fecha"] else "",
             "venta": float(b["venta"]) if b["venta"] is not None else None}
            for b in bookings_aplicados
        ],
        "bookings_disponibles": bookings_disponibles,
        "motivos_perdida": [{"id": m["id"], "nombre": m["nombre"]} for m in motivos_perdida],
        "solicitudes_maritimo": [
            {"id": s["id"], "referencia": s["referencia"], "tipo_embarque": s["tipo_embarque"] or "",
             "estado": s["estado"], "fecha_creacion": s["fecha_creacion"], "creado_por": s["creado_por"] or "",
             "solicitud_en": s["solicitud_en"], "fecha_entrega": s["fecha_entrega"],
             "diferencia": s["diferencia"], "es_nuevo": s["es_nuevo"]}
            for s in solicitudes_maritimo
        ],
        "pricing_respuestas": pricing_respuestas,
        "solicitudes_transporte_terrestre": [
            {"id": s["id"], "referencia": s["referencia"], "tipo_embarque": s["tipo_embarque"] or "",
             "estado": s["estado"], "fecha_creacion": s["fecha_creacion"], "creado_por": s["creado_por"] or "",
             "solicitud_en": s["solicitud_en"], "fecha_entrega": s["fecha_entrega"],
             "diferencia": s["diferencia"], "es_nuevo": s["es_nuevo"],
             "archivos": archivos_tti_por_solicitud.get(s["id"], []),
             "respuestas": respuestas_por_solicitud["tti"].get(s["id"], [])}
            for s in solicitudes_transporte_terrestre
        ],
        "transporte_terrestre_respuestas": transporte_terrestre_respuestas,
        "solicitudes_transporte_nacional": [
            {"id": s["id"], "referencia": s["referencia"], "tipo_servicio": s["tipo_servicio"] or "",
             "estado": s["estado"], "fecha_creacion": s["solicitud_en"], "creado_por": s["creado_por"] or "",
             "solicitud_en": s["solicitud_en"], "fecha_entrega": s["fecha_entrega"],
             "diferencia": s["diferencia"], "es_nuevo": s["es_nuevo"],
             "archivos": archivos_tn_por_solicitud.get(s["id"], []),
             "respuestas": respuestas_por_solicitud["tn"].get(s["id"], [])}
            for s in solicitudes_transporte_nacional
        ],
        "transporte_nacional_respuestas": transporte_nacional_respuestas,
    }


def clonar_cotizacion_crm(cotizacion_id):
    """Duplica una cotización (encabezado + líneas de producto) con un ID y
    fecha de creación nuevos; si el vencimiento era a N días, se recalcula
    desde hoy. Regresa el `id` interno de la copia, o None si el original
    no existe."""
    db = get_db()
    original = db.execute("SELECT vencimiento_modo, fecha_vencimiento, cliente_folio FROM crm_cotizaciones WHERE id = %s", (cotizacion_id,)).fetchone()
    if original is None:
        db.close()
        return None
    if not usuario_puede_ver_cotizacion(db, original["cliente_folio"], cotizacion_id):
        db.close()
        return None

    nuevo_id_cotizacion = generar_id_cotizacion(db)
    fecha_creacion = datetime.now(TZ_LOCAL).date()
    if original["vencimiento_modo"] in VENCIMIENTO_DIAS:
        fecha_vencimiento = (fecha_creacion + timedelta(days=int(original["vencimiento_modo"]))).isoformat()
    else:
        fecha_vencimiento = original["fecha_vencimiento"]

    creado_por_user_id = session.get("usuario_id") or None
    fila_nueva = db.execute("""
        INSERT INTO crm_cotizaciones (
            id_cotizacion, nombre_cotizacion, fecha_creacion, fecha_vencimiento, vencimiento_modo,
            cliente_folio, cliente_prospecto, contacto_id,
            origen, destino, hazmat, hazmat_clase, hazmat_un_imo,
            incoterm_id, modalidad_id, tipo_ingreso_egreso_id,
            estibable, tiempo_traslado, via, seguro_mercancia,
            profit_estimado, tipo_cambio, descripcion, creado_por_user_id
        )
        SELECT %s, nombre_cotizacion, %s, %s, vencimiento_modo,
               cliente_folio, cliente_prospecto, contacto_id,
               origen, destino, hazmat, hazmat_clase, hazmat_un_imo,
               incoterm_id, modalidad_id, tipo_ingreso_egreso_id,
               estibable, tiempo_traslado, via, seguro_mercancia,
               profit_estimado, tipo_cambio, descripcion, %s
        FROM crm_cotizaciones WHERE id = %s
        RETURNING id
    """, (nuevo_id_cotizacion, fecha_creacion, fecha_vencimiento, creado_por_user_id, cotizacion_id)).fetchone()
    nuevo_id = fila_nueva["id"]

    db.execute("""
        INSERT INTO crm_cotizacion_productos
            (cotizacion_id, producto_id, producto_texto, cantidad, precio_unitario, moneda, causa_impuesto, impuesto, orden)
        SELECT %s, producto_id, producto_texto, cantidad, precio_unitario, moneda, causa_impuesto, impuesto, orden
        FROM crm_cotizacion_productos WHERE cotizacion_id = %s
    """, (nuevo_id, cotizacion_id))

    db.commit()
    db.close()
    return nuevo_id


def opciones_incoterm_modalidad_crm():
    db = get_db()
    incoterms = db.execute("SELECT id, nombre FROM crm_incoterms ORDER BY nombre").fetchall()
    modalidades = db.execute("SELECT id, nombre FROM crm_modalidades ORDER BY nombre").fetchall()
    db.close()
    return incoterms, modalidades


def opciones_tipo_producto_crm():
    """Catálogo único Tipo Ingreso/Egreso: su nombre es lo que se usa como
    'Producto' tanto en el encabezado de la cotización como en cada línea.
    Solo se ofrecen los que sí generan ingreso (naturaleza INGRESO o AMBOS
    — AMBOS aplica tanto a ingreso como egreso) y que ya traen un Producto
    asignado (AEREO, ADUANA, MARITIMO, TERRESTRE, SEGURO) — es lo que
    alimenta el primer desplegable (Producto); el segundo (Nombre) se
    filtra en el navegador contra estos mismos datos."""
    db = get_db()
    tipos = db.execute("""
        SELECT id, nombre, producto FROM crm_tipos_ingreso_egreso
        WHERE naturaleza IN ('INGRESO', 'AMBOS') AND producto IS NOT NULL AND producto <> ''
        ORDER BY producto, nombre
    """).fetchall()
    db.close()
    return tipos


def opciones_clientes_cotizacion_crm(plazas_permitidas=None, vendedor_forzado=None, desarrollador_forzado=None,
                                      vendedores_permitidos=None, desarrolladores_permitidos=None):
    """Clientes que puede elegir el usuario en sesión al crear/editar una
    cotización (select "Cliente"): mismo criterio de plaza y "solo su
    información" que el resto del CRM (construir_clientes_crm) — antes no
    filtraba nada y cualquiera veía el catálogo completo de clientes."""
    db = get_db()
    plaza_por_vendedor = {
        normalizar(r["vendedor"]): r["plaza"] for r in db.execute("SELECT vendedor, plaza FROM catalogo_vendedores")
    }
    clientes_raw = db.execute(
        "SELECT folio, razon_social, vendedor, desarrollador FROM asignacion_de_clientes WHERE folio IS NOT NULL ORDER BY razon_social"
    ).fetchall()
    db.close()

    vendedor_forzado_norm = normalizar(vendedor_forzado) if vendedor_forzado else None
    vendedores_permitidos_norm = {normalizar(v) for v in vendedores_permitidos} if vendedores_permitidos is not None else None
    clientes = []
    for r in clientes_raw:
        vkey = normalizar(r["vendedor"])
        plaza = plaza_por_vendedor.get(vkey, "#N/D")
        # Un desarrollador con "solo su información" siempre puede cotizar a
        # SUS clientes, aunque el vendedor del cliente no tenga plaza o esté
        # en otra (p. ej. un vendedor nuevo todavía sin catálogo).
        es_cliente_propio = desarrollador_forzado is not None and coincide_desarrollador(desarrollador_forzado, r["desarrollador"])
        if plazas_permitidas is not None and plaza not in plazas_permitidas and not es_cliente_propio:
            continue
        if vendedor_forzado_norm is not None and vkey != vendedor_forzado_norm:
            continue
        if vendedores_permitidos_norm is not None and vkey not in vendedores_permitidos_norm:
            continue
        if vendedores_permitidos_norm is not None and vkey not in vendedores_permitidos_norm:
            continue
        if desarrollador_forzado is not None and not coincide_desarrollador(desarrollador_forzado, r["desarrollador"]):
            continue
        if desarrolladores_permitidos is not None and not any(
            coincide_desarrollador(d, r["desarrollador"]) for d in desarrolladores_permitidos
        ):
            continue
        clientes.append(r)
    return clientes


def opciones_contactos_cotizacion_crm(plazas_permitidas=None, vendedor_forzado=None, desarrollador_forzado=None,
                                       vendedores_permitidos=None, desarrolladores_permitidos=None):
    """Contactos que puede elegir el usuario en sesión al crear/editar una
    cotización (select "Contacto"): mismo criterio que
    construir_contactos_crm — un contacto solo aparece si al menos uno de
    sus clientes asociados cae en su plaza/vendedor permitido; uno sin
    ningún cliente asociado no aparece para nadie con restricción de
    plaza/vendedor."""
    db = get_db()
    plaza_por_vendedor = {
        normalizar(r["vendedor"]): r["plaza"] for r in db.execute("SELECT vendedor, plaza FROM catalogo_vendedores")
    }
    contactos_raw = db.execute("""
        SELECT c.id, c.nombre, c.apellido,
               COALESCE(array_agg(DISTINCT ac.vendedor) FILTER (WHERE ac.vendedor IS NOT NULL), '{}') AS vendedores,
               COALESCE(array_agg(DISTINCT ac.desarrollador) FILTER (WHERE ac.desarrollador IS NOT NULL), '{}') AS desarrolladores
        FROM crm_contactos c
        LEFT JOIN crm_contacto_clientes cc ON cc.contacto_id = c.id
        LEFT JOIN asignacion_de_clientes ac ON ac.folio = cc.cliente_folio
        GROUP BY c.id
        ORDER BY c.nombre, c.apellido
    """).fetchall()
    db.close()

    vendedor_forzado_norm = normalizar(vendedor_forzado) if vendedor_forzado else None
    contactos = []
    for r in contactos_raw:
        vendedores_contacto = {normalizar(v) for v in r["vendedores"]}
        plazas_contacto = {plaza_por_vendedor.get(v, "#N/D") for v in vendedores_contacto}
        if plazas_permitidas is not None and not (plazas_contacto & plazas_permitidas):
            continue
        if vendedor_forzado_norm is not None and vendedor_forzado_norm not in vendedores_contacto:
            continue
        if vendedores_permitidos is not None and not (vendedores_contacto & {normalizar(v) for v in vendedores_permitidos}):
            continue
        if desarrollador_forzado is not None:
            desarrolladores_contacto = r["desarrolladores"]
            if desarrolladores_contacto and not any(coincide_desarrollador(desarrollador_forzado, d) for d in desarrolladores_contacto):
                continue
        if desarrolladores_permitidos is not None:
            desarrolladores_contacto = r["desarrolladores"]
            if desarrolladores_contacto and not any(
                coincide_desarrollador(d, dc) for d in desarrolladores_permitidos for dc in desarrolladores_contacto
            ):
                continue
        contactos.append(r)
    return contactos


def parse_numero_formato_miles(texto):
    # Se toleran "$", espacios y la moneda escrita ("$5,150", "5150 USD",
    # "1 pz"): antes un precio así se descartaba en silencio y el concepto
    # no se guardaba, aunque la pantalla sí lo sumaba en el total.
    texto = re.sub(r"[^0-9.\-]", "", (texto or "").strip().replace(",", ""))
    if not texto:
        return None, None
    try:
        return float(texto), None
    except ValueError:
        return None, "no es un número válido"


def guardar_cotizacion_crm(cotizacion_id):
    """Crea o actualiza una cotización. Regresa (None, cotizacion_id) si
    guardó bien (cotizacion_id es el nuevo id si se estaba creando), o
    (mensaje_de_error, None) si algo obligatorio faltó o un número vino mal."""
    nombre_cotizacion = request.form.get("nombre_cotizacion", "").strip()[:60]
    contacto_id_raw = request.form.get("contacto_id", "").strip()
    contacto_id = int(contacto_id_raw) if contacto_id_raw.isdigit() else None

    es_prospecto = request.form.get("es_prospecto") == "si"
    cliente_folio_raw = request.form.get("cliente_folio", "").strip()
    cliente_prospecto = request.form.get("cliente_prospecto", "").strip()[:120]
    if es_prospecto:
        if not cliente_prospecto:
            return "Captura el nombre del prospecto.", None
        cliente_folio = None
    else:
        if not cliente_folio_raw.isdigit():
            return "Selecciona un cliente (o marca Prospecto).", None
        cliente_folio = int(cliente_folio_raw)
        cliente_prospecto = None

    origen = request.form.get("origen", "").strip()[:50]
    destino = request.form.get("destino", "").strip()[:50]
    if not origen or not destino:
        return "Origen y Destino son obligatorios.", None

    hazmat = request.form.get("hazmat") == "si"
    hazmat_clase = request.form.get("hazmat_clase", "").strip()[:50] if hazmat else None
    hazmat_un_imo = request.form.get("hazmat_un_imo", "").strip()[:50] if hazmat else None

    incoterm_id = request.form.get("incoterm_id") or None
    incoterm_id = int(incoterm_id) if incoterm_id else None
    modalidad_id = request.form.get("modalidad_id") or None
    modalidad_id = int(modalidad_id) if modalidad_id else None

    estibable = request.form.get("estibable") == "si"
    seguro_mercancia = request.form.get("seguro_mercancia") == "si"
    tiempo_traslado = request.form.get("tiempo_traslado", "").strip()[:30]
    via = request.form.get("via", "").strip()[:60]
    descripcion = request.form.get("descripcion", "").strip()
    # Checkboxes reales (no <select>): si no vienen marcados, el campo ni
    # siquiera se manda con el formulario, así que ausente = False.
    mostrar_columna_impuesto = request.form.get("mostrar_columna_impuesto") == "si"
    mostrar_totales = request.form.get("mostrar_totales") == "si"

    vencimiento_modo = request.form.get("vencimiento_modo", "libre").strip()
    if vencimiento_modo not in VENCIMIENTO_DIAS + ("libre",):
        return "Fecha de vencimiento inválida.", None
    fecha_vencimiento_libre = fecha_valida_o_vacia(request.form.get("fecha_vencimiento_libre", ""))
    if vencimiento_modo == "libre" and not fecha_vencimiento_libre:
        return "Captura la fecha de vencimiento.", None

    profit_estimado, error_profit = parse_numero_formato_miles(request.form.get("profit_estimado", ""))
    if error_profit:
        return f"Profit estimado {error_profit}.", None
    tipo_cambio, error_tc = parse_numero_formato_miles(request.form.get("tipo_cambio", ""))
    if error_tc:
        return f"Tipo de cambio {error_tc}.", None

    db = get_db()
    # Incoterm y Modalidad son catálogos: solo se aceptan valores existentes
    # (el personal ya no puede dar de alta nuevos desde la cotización).
    if incoterm_id and not db.execute("SELECT 1 FROM crm_incoterms WHERE id = %s", (incoterm_id,)).fetchone():
        incoterm_id = None
    if modalidad_id and not db.execute("SELECT 1 FROM crm_modalidades WHERE id = %s", (modalidad_id,)).fetchone():
        modalidad_id = None
    if cotizacion_id is None:
        fecha_creacion = datetime.now(TZ_LOCAL).date()
    else:
        fila_actual = db.execute(
            "SELECT fecha_creacion FROM crm_cotizaciones WHERE id = %s", (cotizacion_id,)
        ).fetchone()
        fecha_creacion = fila_actual["fecha_creacion"]

    if vencimiento_modo == "libre":
        fecha_vencimiento = fecha_vencimiento_libre
    else:
        fecha_vencimiento = (fecha_creacion + timedelta(days=int(vencimiento_modo))).isoformat()

    if cotizacion_id is None:
        id_cotizacion = generar_id_cotizacion(db)
        creado_por_user_id = session.get("usuario_id") or None
        fila_nueva = db.execute("""
            INSERT INTO crm_cotizaciones (
                id_cotizacion, nombre_cotizacion, fecha_creacion, fecha_vencimiento, vencimiento_modo,
                cliente_folio, cliente_prospecto, contacto_id,
                origen, destino, hazmat, hazmat_clase, hazmat_un_imo,
                incoterm_id, modalidad_id,
                estibable, tiempo_traslado, via, seguro_mercancia,
                profit_estimado, tipo_cambio, descripcion, creado_por_user_id,
                mostrar_columna_impuesto, mostrar_totales
            ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            RETURNING id
        """, (
            id_cotizacion, nombre_cotizacion, fecha_creacion, fecha_vencimiento, vencimiento_modo,
            cliente_folio, cliente_prospecto, contacto_id,
            origen, destino, hazmat, hazmat_clase, hazmat_un_imo,
            incoterm_id, modalidad_id,
            estibable, tiempo_traslado, via, seguro_mercancia,
            profit_estimado, tipo_cambio, descripcion, creado_por_user_id,
            mostrar_columna_impuesto, mostrar_totales,
        )).fetchone()
        cotizacion_id = fila_nueva["id"]
    else:
        db.execute("""
            UPDATE crm_cotizaciones SET
                nombre_cotizacion = %s, fecha_vencimiento = %s, vencimiento_modo = %s,
                cliente_folio = %s, cliente_prospecto = %s, contacto_id = %s,
                origen = %s, destino = %s, hazmat = %s, hazmat_clase = %s, hazmat_un_imo = %s,
                incoterm_id = %s, modalidad_id = %s,
                estibable = %s, tiempo_traslado = %s, via = %s,
                seguro_mercancia = %s, profit_estimado = %s, tipo_cambio = %s, descripcion = %s,
                mostrar_columna_impuesto = %s, mostrar_totales = %s
            WHERE id = %s
        """, (
            nombre_cotizacion, fecha_vencimiento, vencimiento_modo,
            cliente_folio, cliente_prospecto, contacto_id,
            origen, destino, hazmat, hazmat_clase, hazmat_un_imo,
            incoterm_id, modalidad_id,
            estibable, tiempo_traslado, via,
            seguro_mercancia, profit_estimado, tipo_cambio, descripcion,
            mostrar_columna_impuesto, mostrar_totales,
            cotizacion_id,
        ))

    guardar_lineas_cotizacion_crm(db, cotizacion_id)

    db.commit()
    db.close()
    return None, cotizacion_id


MONEDAS_VALIDAS = ("USD", "MXN", "EUR")


def guardar_lineas_cotizacion_crm(db, cotizacion_id):
    """Reemplaza las líneas de producto de una cotización con las que vengan
    en el formulario (arrays paralelos linea_producto_id / linea_producto_texto /
    linea_cantidad / linea_precio_unitario / linea_moneda, uno por fila
    agregada con '+ Agregar producto'). Una línea sin producto de catálogo
    usa linea_producto_texto ("Sin producto", texto libre en mayúsculas).
    Filas sin producto (ni catálogo ni texto) o sin cantidad/precio
    numéricos se ignoran."""
    productos = request.form.getlist("linea_producto_id")
    productos_texto = request.form.getlist("linea_producto_texto")
    cantidades = request.form.getlist("linea_cantidad")
    precios = request.form.getlist("linea_precio_unitario")
    monedas = request.form.getlist("linea_moneda")
    causa_impuestos = request.form.getlist("linea_causa_impuesto")
    impuestos = request.form.getlist("linea_impuesto")
    observaciones_lineas = request.form.getlist("linea_observaciones")

    db.execute("DELETE FROM crm_cotizacion_productos WHERE cotizacion_id = %s", (cotizacion_id,))
    orden = 0
    for i, (cantidad_raw, precio_raw) in enumerate(zip(cantidades, precios)):
        producto_id_raw = productos[i] if i < len(productos) else ""
        producto_texto = (productos_texto[i].strip().upper()[:100] if i < len(productos_texto) else "") or None
        producto_id = int(producto_id_raw) if producto_id_raw.isdigit() else None
        if producto_texto:
            producto_id = None
        elif producto_id is None:
            continue
        cantidad, _ = parse_numero_formato_miles(cantidad_raw)
        precio, _ = parse_numero_formato_miles(precio_raw)
        if cantidad is None or precio is None:
            continue
        moneda = monedas[i] if i < len(monedas) and monedas[i] in MONEDAS_VALIDAS else "MXN"
        causa_impuesto = i < len(causa_impuestos) and causa_impuestos[i] == "si"
        impuesto = 0.0
        if causa_impuesto:
            impuesto, _ = parse_numero_formato_miles(impuestos[i] if i < len(impuestos) else "")
            impuesto = impuesto or 0.0
        observaciones = (observaciones_lineas[i].strip()[:70] if i < len(observaciones_lineas) else "") or None
        db.execute(
            "INSERT INTO crm_cotizacion_productos "
            "(cotizacion_id, producto_id, producto_texto, cantidad, precio_unitario, moneda, causa_impuesto, impuesto, orden, observaciones) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (cotizacion_id, producto_id, producto_texto, cantidad, precio, moneda, causa_impuesto, impuesto, orden, observaciones),
        )
        orden += 1


def agrupar_nav_crm(slug_activo):
    """Arma la barra lateral del CRM agrupada (sin grupo, Catálogos, Administración),
    marcando como activo el item que corresponde a la sección actual. Los
    catálogos de CRM_CATALOGOS_SOLO_ADMIN ni siquiera se listan para quien
    no sea administrador (Contactos es la excepción, sigue visible)."""
    es_admin = bool(permisos_frescos_usuario().get("es_admin"))
    grupos_orden = [None, "Catálogos", "Administración"]
    grupos = []
    for nombre_grupo in grupos_orden:
        items = [
            {**item, "activo": item["slug"] == slug_activo}
            for item in CRM_NAV
            if item["grupo"] == nombre_grupo and (es_admin or item["slug"] not in CRM_CATALOGOS_SOLO_ADMIN)
        ]
        if items:
            grupos.append({"nombre": nombre_grupo, "elementos": items})
    return grupos


@app.route("/crm")
@crm_required
def crm():
    return redirect(url_for("crm_seccion", slug="inicio"))


@app.route("/crm/<slug>")
@crm_required
def crm_seccion(slug):
    item = next((i for i in CRM_NAV if i["slug"] == slug), None)
    if item is None:
        return redirect(url_for("crm_seccion", slug="tareas"))
    if slug in CRM_CATALOGOS_SOLO_ADMIN and not permisos_frescos_usuario().get("es_admin"):
        flash("Ese catálogo es solo para administradores.")
        return redirect(url_for("crm_seccion", slug="inicio"))

    nav_groups = agrupar_nav_crm(slug)
    if slug == "inicio":
        hoy = datetime.now(TZ_LOCAL).date()
        # Filtro de Mes (default: mes en curso). En el mes en curso se usan
        # los botones Hoy/Semana/Mes (default Semana); en un mes anterior se
        # deshabilitan y se muestra el mes completo.
        mes_actual_inicio = hoy.strftime("%Y-%m")
        meses_inicio_opciones = [o for o in opciones_mes() if o["value"] <= mes_actual_inicio][::-1]
        mes_inicio = request.args.get("mes", "").strip()
        if mes_inicio not in {o["value"] for o in meses_inicio_opciones}:
            mes_inicio = mes_actual_inicio
        if mes_inicio == mes_actual_inicio:
            periodo = request.args.get("periodo", "semana")
            if periodo not in ("hoy", "semana", "mes"):
                periodo = "semana"
            fecha_inicio, fecha_fin = rango_periodo_crm(periodo, hoy)
        else:
            periodo = "mes"
            anio_ini, mes_num_ini = (int(x) for x in mes_inicio.split("-"))
            fecha_inicio = date(anio_ini, mes_num_ini, 1)
            fecha_fin = date(anio_ini, mes_num_ini, calendar.monthrange(anio_ini, mes_num_ini)[1])
        plaza_filtro = request.args.get("plaza", "").strip()
        vendedor_forzado = vendedor_forzado_usuario()
        desarrollador_forzado = desarrollador_forzado_usuario()
        vendedor_filtro = vendedor_forzado or ("" if desarrollador_forzado else request.args.get("vendedor", "").strip())
        # Vendedor y Desarrollador son mutuamente excluyentes (ver
        # crm_inicio.html: el select del otro se deshabilita en cuanto se
        # elige uno) — si de todos modos llegan los dos en la URL (ej. un
        # enlace viejo editado a mano), Vendedor manda y se ignora
        # Desarrollador, en vez de combinarlos. Un usuario con "Solo ver sus
        # cuentas" (desarrollador_forzado) siempre manda sobre cualquier
        # vendedor/desarrollador que llegue por la URL.
        desarrollador_filtro = desarrollador_forzado or ("" if vendedor_filtro else request.args.get("desarrollador", "").strip())
        datos = construir_inicio_crm(
            periodo, fecha_inicio, fecha_fin, plaza_filtro, vendedor_filtro, plazas_permitidas_usuario(),
            creador_extra_cotizaciones=creador_extra_para_vendedor(vendedor_filtro),
            desarrollador_filtro=desarrollador_filtro,
            vendedores_permitidos=vendedores_permitidos_usuario(), desarrolladores_permitidos=desarrolladores_permitidos_usuario(),
        )
        if vendedor_forzado:
            datos["vendedores_opciones"] = [vendedor_forzado]
        if desarrollador_forzado:
            datos["desarrolladores_opciones"] = [desarrollador_forzado]
        return render_template(
            "crm_inicio.html", nav_groups=nav_groups, titulo_pagina=item["texto"],
            periodo=periodo, fecha_inicio=fecha_inicio.isoformat(), fecha_fin=fecha_fin.isoformat(),
            mes_inicio=mes_inicio, meses_inicio_opciones=meses_inicio_opciones, es_mes_en_curso=(mes_inicio == mes_actual_inicio),
            plaza_filtro=plaza_filtro, vendedor_filtro=vendedor_filtro, desarrollador_filtro=desarrollador_filtro,
            serie_json=json_para_js(datos["serie"]), **datos,
        )

    if slug == "resultados":
        hoy = datetime.now(TZ_LOCAL).date()
        anio_cerrado = hoy.year if hoy.month > 1 else hoy.year - 1
        mes_cerrado = hoy.month - 1 if hoy.month > 1 else 12
        mes_default = f"{anio_cerrado}-{mes_cerrado:02d}"
        # "Meses" (plural, checkboxes) es lo nuevo — permite marcar cualquier
        # combinación de meses (no necesariamente contiguos) para ver su
        # acumulado. Se conserva "mes" (singular) como respaldo por si llega
        # un enlace viejo. Sin nada en la URL, se cae al único mes cerrado
        # más reciente — mismo comportamiento de siempre.
        meses_param = [m for m in request.args.getlist("meses") if m in MESES_VALIDOS]
        if not meses_param:
            mes_param = request.args.get("mes", "").strip()
            meses_param = [mes_param if mes_param in MESES_VALIDOS else mes_default]
        meses_seleccionados = sorted(set(meses_param))
        es_acumulado = len(meses_seleccionados) > 1
        mes_seleccionado = meses_seleccionados[-1]
        anio_sel, mes_num_sel = (int(x) for x in mes_seleccionado.split("-"))
        fecha_inicio_mes = date(anio_sel, mes_num_sel, 1)
        fecha_fin_mes = date(anio_sel, mes_num_sel, calendar.monthrange(anio_sel, mes_num_sel)[1])
        plaza_filtro = request.args.get("plaza", "").strip()
        vendedor_forzado = vendedor_forzado_usuario()
        desarrollador_forzado = desarrollador_forzado_usuario()
        vendedor_filtro = vendedor_forzado or ("" if desarrollador_forzado else request.args.get("vendedor", "").strip())
        # "Solo ver sus cuentas" (desarrollador) no tiene selector propio en
        # Resultados todavía — se fuerza directo, sin pasar por la URL, para
        # que un usuario así restringido siempre vea únicamente el
        # Scorecard/detalle de su desarrollador, igual que ya pasa con
        # vendedor_forzado.
        desarrollador_filtro = desarrollador_forzado
        creador_extra = creador_extra_para_vendedor(vendedor_filtro)

        plazas_permitidas = plazas_permitidas_usuario()
        tendencia_svg = None
        meses_seleccionados_larga = None

        if es_acumulado:
            resultado = construir_resultados_acumulado(
                meses_seleccionados, plaza_filtro, vendedor_filtro, plazas_permitidas,
                creador_extra_cotizaciones=creador_extra, desarrollador_filtro=desarrollador_filtro,
                vendedores_permitidos=vendedores_permitidos_usuario(), desarrolladores_permitidos=desarrolladores_permitidos_usuario(),
            )
            datos = resultado
            kpis = dict(resultado["kpis"])
            for campo in ("cotizaciones", "ganadas", "perdidas", "bookings", "venta", "profit", "clientes_nuevos", "customer_facing_visit", "virtual_meeting", "calls"):
                kpis[f"{campo}_delta"] = None
                kpis[f"{campo}_anterior"] = 0
            etiqueta_meses = {opt["value"]: opt["label"].split(" - ")[0] for opt in opciones_mes()}
            meses_seleccionados_larga = ", ".join(
                f"{etiqueta_meses.get(m, m)} {m[:4]}" for m in meses_seleccionados
            )
            detalle = dict(resultado["detalle_ultimo_mes"] or {})
            por_estatus = resultado["cotizaciones_por_estatus"]
            detalle["clientes_nuevos_detalle"] = resultado["clientes_nuevos_detalle"]
            detalle["cotizaciones_vigentes"] = por_estatus["vigente"]
            detalle["cotizaciones_vencidas"] = por_estatus["vencido"]
            detalle["cotizaciones_ganadas"] = por_estatus["ganada"]
            detalle["cotizaciones_perdidas"] = por_estatus["perdida"]
            plazas_opciones_set = set()
            for m in meses_seleccionados:
                plazas_opciones_set.update(plazas_con_presupuesto(m, plazas_permitidas))
            plazas_opciones_resultados = sorted(plazas_opciones_set)
        else:
            datos = construir_inicio_crm(
                "mes", fecha_inicio_mes, fecha_fin_mes, plaza_filtro, vendedor_filtro, plazas_permitidas,
                creador_extra_cotizaciones=creador_extra, desarrollador_filtro=desarrollador_filtro,
                vendedores_permitidos=vendedores_permitidos_usuario(), desarrolladores_permitidos=desarrolladores_permitidos_usuario(),
            )
            kpis = datos["kpis"]
            detalle = construir_detalle_resultados_mes(
                fecha_inicio_mes, fecha_fin_mes, plaza_filtro, vendedor_filtro, plazas_permitidas,
                creador_extra_cotizaciones=creador_extra, desarrollador_filtro=desarrollador_filtro,
                vendedores_permitidos=vendedores_permitidos_usuario(), desarrolladores_permitidos=desarrolladores_permitidos_usuario(),
            )
            plazas_opciones_resultados = plazas_con_presupuesto(mes_seleccionado, plazas_permitidas)

        if vendedor_forzado:
            datos["vendedores_opciones"] = [vendedor_forzado]
        scorecard = None
        scorecard_tipo = None
        scorecard_titulo = None
        if vendedor_filtro:
            resumen = datos["resumen_vendedor"].get(normalizar(vendedor_filtro))
            scorecard = construir_scorecard_vendedor(resumen)
            scorecard_tipo = "vendedor"
            scorecard_titulo = vendedor_filtro
        elif desarrollador_filtro:
            resumen = datos["ranking_desarrolladores"][0] if datos["ranking_desarrolladores"] else None
            scorecard = construir_scorecard_vendedor(resumen)
            scorecard_tipo = "desarrollador"
            scorecard_titulo = desarrollador_filtro
        elif plaza_filtro:
            resumenes_plaza = [r for r in datos["resumen_vendedor"].values() if r["plaza"] == plaza_filtro]
            scorecard = construir_scorecard_grupo(resumenes_plaza)
            scorecard_tipo = "grupo"
            scorecard_titulo = plaza_filtro
        else:
            scorecard = construir_scorecard_grupo(list(datos["resumen_vendedor"].values()))
            scorecard_tipo = "compania"
            scorecard_titulo = "Todas las plazas"

        if scorecard and not desarrollador_filtro and not es_acumulado:
            # Año en curso: de enero al mes seleccionado (en enero no hay
            # tendencia que graficar — construir_svg_tendencia regresa None
            # con menos de 2 meses, y la gráfica simplemente no aparece).
            # construir_tendencia_resultado todavía no soporta desarrollador
            # ni una selección libre de meses, así que por ahora se omite la
            # tendencia en esos casos en vez de mostrar una equivocada.
            puntos_tendencia = construir_tendencia_resultado(
                plaza_filtro, vendedor_filtro, mes_seleccionado, mes_num_sel, plazas_permitidas,
                creador_extra_cotizaciones=creador_extra,
                vendedores_permitidos=vendedores_permitidos_usuario(), desarrolladores_permitidos=desarrolladores_permitidos_usuario(),
            )
            tendencia_svg = construir_svg_tendencia(puntos_tendencia)

        return render_template(
            "crm_resultados.html", nav_groups=nav_groups, titulo_pagina=item["texto"],
            mes_seleccionado=mes_seleccionado, meses_seleccionados=meses_seleccionados, opciones_mes=opciones_mes(),
            es_acumulado=es_acumulado, meses_seleccionados_larga=meses_seleccionados_larga, mes_default=mes_default,
            kpis=kpis,
            fecha_inicio_larga=datos.get("fecha_inicio_larga"), fecha_fin_larga=datos.get("fecha_fin_larga"),
            etiqueta_anterior=datos.get("etiqueta_anterior"),
            plaza_filtro=plaza_filtro, vendedor_filtro=vendedor_filtro,
            plazas_opciones=plazas_opciones_resultados,
            vendedores_opciones=datos["vendedores_opciones"],
            scorecard=scorecard, scorecard_tipo=scorecard_tipo, scorecard_titulo=scorecard_titulo,
            tendencia_svg=tendencia_svg, detalle=detalle,
        )

    if slug == "booking":
        hoy = datetime.now(TZ_LOCAL).date()
        fecha_inicio_default = hoy.replace(day=1).isoformat()
        fecha_fin_default = hoy.isoformat()
        fecha_inicio = fecha_valida_o_vacia(request.args.get("fecha_inicio", "")) or fecha_inicio_default
        fecha_fin = fecha_valida_o_vacia(request.args.get("fecha_fin", "")) or fecha_fin_default
        bookings, total_bookings = construir_booking_crm(
            plazas_permitidas_usuario(), fecha_inicio, fecha_fin, vendedor_forzado=vendedor_forzado_usuario(),
            vendedores_permitidos=vendedores_permitidos_usuario(),
        )
        return render_template(
            "crm_booking.html", nav_groups=nav_groups, titulo_pagina=item["texto"],
            bookings=bookings, total_bookings=total_bookings,
            fecha_inicio=fecha_inicio, fecha_fin=fecha_fin,
            filtro_personalizado=(fecha_inicio != fecha_inicio_default or fecha_fin != fecha_fin_default),
        )

    if slug == "clientes":
        clientes = construir_clientes_crm(
            plazas_permitidas_usuario(), vendedor_forzado_usuario(), desarrollador_forzado_usuario(),
            vendedores_permitidos_usuario(), desarrolladores_permitidos_usuario(),
        )
        return render_template("crm_clientes.html", nav_groups=nav_groups, titulo_pagina=item["texto"], clientes=clientes)

    if slug == "contactos":
        contactos = construir_contactos_crm(
            plazas_permitidas_usuario(), vendedor_forzado_usuario(), desarrollador_forzado_usuario(),
            vendedores_permitidos_usuario(), desarrolladores_permitidos_usuario(),
        )
        return render_template("crm_contactos.html", nav_groups=nav_groups, titulo_pagina=item["texto"], contactos=contactos)

    if slug == "cotizaciones":
        cotizaciones = construir_cotizaciones_crm(
            plazas_permitidas_usuario(), vendedor_forzado_usuario(), creador_extra_cotizaciones_usuario(),
            desarrollador_forzado_usuario(),
            solo_propias=cotizaciones_solo_propias_usuario(), usuario_id_actual=session.get("usuario_id"),
            vendedores_permitidos=vendedores_permitidos_usuario(), desarrolladores_permitidos=desarrolladores_permitidos_usuario(),
        )
        return render_template("crm_cotizaciones.html", nav_groups=nav_groups, titulo_pagina=item["texto"], cotizaciones=cotizaciones)

    if slug == "grupo":
        grupos = construir_grupos_crm(
            plazas_permitidas_usuario(), vendedor_forzado_usuario(), desarrollador_forzado_usuario(),
            vendedores_permitidos_usuario(), desarrolladores_permitidos_usuario(),
        )
        return render_template("crm_grupos.html", nav_groups=nav_groups, titulo_pagina=item["texto"], grupos=grupos)

    return render_template("crm_placeholder.html", nav_groups=nav_groups, titulo_pagina=item["texto"])


@app.route("/crm/grupos/buscar-clientes")
@crm_required
@crm_catalogo_admin_required
def crm_grupos_buscar_clientes():
    """Búsqueda en vivo de clientes para agregarlos a un grupo — nunca se
    manda la lista completa (son miles) al navegador, solo coincidencias."""
    q = (request.args.get("q") or "").strip()
    if len(q) < 2:
        return {"resultados": []}
    grupo_id_raw = (request.args.get("grupo_id") or "").strip()
    plazas_permitidas = plazas_permitidas_usuario()

    db = get_db()
    plaza_por_vendedor = {}
    for r in db.execute("SELECT vendedor, plaza FROM catalogo_vendedores"):
        plaza_por_vendedor[normalizar(r["vendedor"])] = r["plaza"]
    filas = db.execute(
        "SELECT folio, razon_social, vendedor FROM asignacion_de_clientes "
        "WHERE razon_social ILIKE %s AND vendedor IS NOT NULL ORDER BY razon_social LIMIT 25",
        (f"%{q}%",),
    ).fetchall()
    ya_en_grupo = set()
    if grupo_id_raw.isdigit():
        ya_en_grupo = {
            r["cliente_folio"]
            for r in db.execute("SELECT cliente_folio FROM crm_grupos_clientes WHERE grupo_id = %s", (int(grupo_id_raw),))
        }
    db.close()

    resultados = []
    for f in filas:
        if f["folio"] in ya_en_grupo:
            continue
        plaza = plaza_por_vendedor.get(normalizar(f["vendedor"]), "#N/D")
        if plazas_permitidas is not None and plaza not in plazas_permitidas:
            continue
        resultados.append({"folio": f["folio"], "nombre": f["razon_social"]})
    return {"resultados": resultados}


@app.route("/crm/grupos/nuevo", methods=["GET", "POST"])
@crm_required
@crm_catalogo_admin_required
def crm_grupo_nuevo():
    if request.method == "POST":
        nombre = (request.form.get("nombre", "") or "").strip()[:120]
        if not nombre:
            flash("El grupo necesita un nombre.")
            return render_template("crm_grupo_form.html", nav_groups=agrupar_nav_crm("grupo"), titulo_pagina="Nuevo grupo")
        db = get_db()
        try:
            fila = db.execute("INSERT INTO crm_grupos (nombre) VALUES (%s) RETURNING id", (nombre,)).fetchone()
            db.commit()
        except psycopg.errors.UniqueViolation:
            db.rollback()
            flash(f'Ya existe un grupo llamado "{nombre}".')
            db.close()
            return render_template("crm_grupo_form.html", nav_groups=agrupar_nav_crm("grupo"), titulo_pagina="Nuevo grupo")
        db.close()
        return redirect(url_for("crm_grupo_detalle", grupo_id=fila["id"]))
    return render_template("crm_grupo_form.html", nav_groups=agrupar_nav_crm("grupo"), titulo_pagina="Nuevo grupo")


@app.route("/crm/grupos/<int:grupo_id>")
@crm_required
@crm_catalogo_admin_required
def crm_grupo_detalle(grupo_id):
    grupo = construir_grupo_detalle_crm(
        grupo_id, plazas_permitidas_usuario(), vendedor_forzado_usuario(), desarrollador_forzado_usuario(),
        vendedores_permitidos_usuario(), desarrolladores_permitidos_usuario(),
    )
    if grupo is None:
        flash("Grupo no encontrado.")
        return redirect(url_for("crm_seccion", slug="grupo"))
    return render_template(
        "crm_grupo_detalle.html", nav_groups=agrupar_nav_crm("grupo"), titulo_pagina=grupo["nombre"], grupo=grupo,
    )


@app.route("/crm/grupos/<int:grupo_id>/renombrar", methods=["POST"])
@crm_required
@crm_catalogo_admin_required
def crm_grupo_renombrar(grupo_id):
    nombre = (request.form.get("nombre", "") or "").strip()[:120]
    if not nombre:
        flash("El grupo necesita un nombre.")
        return redirect(url_for("crm_grupo_detalle", grupo_id=grupo_id))
    db = get_db()
    try:
        db.execute("UPDATE crm_grupos SET nombre = %s WHERE id = %s", (nombre, grupo_id))
        db.commit()
    except psycopg.errors.UniqueViolation:
        db.rollback()
        flash(f'Ya existe un grupo llamado "{nombre}".')
    db.close()
    return redirect(url_for("crm_grupo_detalle", grupo_id=grupo_id))


@app.route("/crm/grupos/<int:grupo_id>/miembros", methods=["POST"])
@crm_required
@crm_catalogo_admin_required
def crm_grupo_miembros(grupo_id):
    accion = request.form.get("accion")
    folio_raw = (request.form.get("cliente_folio", "") or "").strip()
    if accion not in ("agregar", "quitar") or not folio_raw.isdigit():
        flash("Solicitud inválida.")
        return redirect(url_for("crm_grupo_detalle", grupo_id=grupo_id))
    folio = int(folio_raw)

    db = get_db()
    grupo = db.execute("SELECT id FROM crm_grupos WHERE id = %s", (grupo_id,)).fetchone()
    if grupo is None:
        db.close()
        flash("Grupo no encontrado.")
        return redirect(url_for("crm_seccion", slug="grupo"))

    if accion == "agregar":
        db.execute(
            "INSERT INTO crm_grupos_clientes (grupo_id, cliente_folio) VALUES (%s, %s) ON CONFLICT DO NOTHING",
            (grupo_id, folio),
        )
    else:
        db.execute("DELETE FROM crm_grupos_clientes WHERE grupo_id = %s AND cliente_folio = %s", (grupo_id, folio))

    sincronizar_contactos_grupo(db, grupo_id)
    db.commit()
    db.close()
    return redirect(url_for("crm_grupo_detalle", grupo_id=grupo_id))


@app.route("/crm/grupos/<int:grupo_id>/eliminar", methods=["POST"])
@crm_required
@crm_catalogo_admin_required
def crm_grupo_eliminar(grupo_id):
    db = get_db()
    db.execute("DELETE FROM crm_grupos WHERE id = %s", (grupo_id,))
    db.commit()
    db.close()
    flash("Grupo eliminado.")
    return redirect(url_for("crm_seccion", slug="grupo"))


@app.route("/crm/clientes/<int:folio>")
@crm_required
def crm_cliente_detalle(folio):
    cliente = construir_cliente_detalle_crm(
        folio, plazas_permitidas_usuario(), vendedor_forzado_usuario(), desarrollador_forzado_usuario(),
        vendedores_permitidos_usuario(), desarrolladores_permitidos_usuario(),
    )
    if cliente is None:
        flash("Cliente no encontrado o sin permiso para verlo.")
        return redirect(url_for("crm_seccion", slug="clientes"))

    cotizaciones = construir_cotizaciones_resumen_crm(cliente_folio=folio)
    nav_groups = agrupar_nav_crm("clientes")
    return render_template(
        "crm_cliente_detalle.html", nav_groups=nav_groups,
        titulo_pagina=cliente["razon_social"], cliente=cliente, cotizaciones=cotizaciones,
    )


@app.route("/crm/contactos/nuevo", methods=["GET", "POST"])
@crm_required
def crm_contacto_nuevo():
    # en_modal: el formulario se abre en una ventana emergente desde la
    # cotización ("+" junto a Contacto); al guardar avisa a la cotización
    # (postMessage) con el contacto nuevo para que quede seleccionado.
    en_modal = request.values.get("modal") == "1"
    if request.method == "POST":
        error = guardar_contacto_crm(None)
        if error:
            flash(error)
        elif en_modal:
            nombre = " ".join(x for x in (request.form.get("nombre", "").strip(), request.form.get("apellido", "").strip()) if x)
            return render_template_string("""<!doctype html><meta charset="utf-8"><script>
              window.parent.postMessage({tipo: 'contacto_creado', id: {{ id|tojson }}, nombre: {{ nombre|tojson }}}, window.location.origin);
            </script><p style="font-family:sans-serif">Contacto guardado.</p>""", id=g._contacto_guardado_id, nombre=nombre)
        else:
            return redirect(url_for("crm_seccion", slug="contactos"))

    clientes, grupos = opciones_clientes_grupos_crm(
        plazas_permitidas_usuario(), vendedor_forzado_usuario(), desarrollador_forzado_usuario(),
        vendedores_permitidos_usuario(), desarrolladores_permitidos_usuario(),
    )
    nav_groups = agrupar_nav_crm("contactos")
    return render_template(
        "crm_contacto_form.html", nav_groups=nav_groups, titulo_pagina="Nuevo contacto",
        contacto=None, clientes=clientes, grupos=grupos,
        # Desde la cotización llega el cliente elegido para ya dejarlo marcado.
        clientes_sel={request.args.get("cliente", type=int)} if request.args.get("cliente", type=int) else set(),
        grupos_sel=set(), clientes_libres=[], en_modal=en_modal,
    )


@app.route("/crm/contactos/<int:contacto_id>")
@crm_required
def crm_contacto_detalle(contacto_id):
    contacto = construir_contacto_detalle_crm(
        contacto_id, plazas_permitidas_usuario(), vendedor_forzado_usuario(), desarrollador_forzado_usuario(),
        vendedores_permitidos_usuario(), desarrolladores_permitidos_usuario(),
    )
    if contacto is None:
        flash("Contacto no encontrado o sin permiso para verlo.")
        return redirect(url_for("crm_seccion", slug="contactos"))

    cotizaciones = construir_cotizaciones_resumen_crm(contacto_id=contacto_id)
    nav_groups = agrupar_nav_crm("contactos")
    nombre_completo = f"{contacto['nombre']} {contacto['apellido']}".strip()
    return render_template(
        "crm_contacto_detalle.html", nav_groups=nav_groups,
        titulo_pagina=nombre_completo, contacto=contacto, cotizaciones=cotizaciones,
    )


@app.route("/crm/contactos/<int:contacto_id>/editar", methods=["GET", "POST"])
@crm_required
def crm_contacto_editar(contacto_id):
    db = get_db()
    if not usuario_puede_ver_contacto(db, contacto_id):
        db.close()
        return "No encontrado", 404
    db.close()

    if request.method == "POST":
        error = guardar_contacto_crm(contacto_id)
        if error:
            flash(error)
        else:
            return redirect(url_for("crm_seccion", slug="contactos"))

    db = get_db()
    contacto = db.execute("SELECT * FROM crm_contactos WHERE id = %s", (contacto_id,)).fetchone()
    if contacto is None:
        db.close()
        return "No encontrado", 404
    clientes_sel = {
        r["cliente_folio"] for r in db.execute(
            "SELECT cliente_folio FROM crm_contacto_clientes WHERE contacto_id = %s", (contacto_id,)
        )
    }
    grupos_sel = {
        r["grupo_id"] for r in db.execute(
            "SELECT grupo_id FROM crm_contacto_grupos WHERE contacto_id = %s", (contacto_id,)
        )
    }
    db.close()

    clientes, grupos = opciones_clientes_grupos_crm(
        plazas_permitidas_usuario(), vendedor_forzado_usuario(), desarrollador_forzado_usuario(),
        vendedores_permitidos_usuario(), desarrolladores_permitidos_usuario(),
    )
    nav_groups = agrupar_nav_crm("contactos")
    return render_template(
        "crm_contacto_form.html", nav_groups=nav_groups, titulo_pagina="Editar contacto",
        contacto=contacto, clientes=clientes, grupos=grupos, clientes_sel=clientes_sel, grupos_sel=grupos_sel,
        clientes_libres=json.loads(contacto["clientes_libres"] or "[]"),
    )


@app.route("/crm/contactos/<int:contacto_id>/eliminar", methods=["POST"])
@crm_required
def crm_contacto_eliminar(contacto_id):
    db = get_db()
    if not usuario_puede_ver_contacto(db, contacto_id):
        db.close()
        return "No encontrado", 404
    db.execute("DELETE FROM crm_contactos WHERE id = %s", (contacto_id,))
    db.commit()
    db.close()
    return redirect(url_for("crm_seccion", slug="contactos"))


@app.route("/crm/cotizaciones/nueva", methods=["GET", "POST"])
@crm_required
def crm_cotizacion_nueva():
    if request.method == "POST":
        error, nuevo_id = guardar_cotizacion_crm(None)
        if error:
            flash(error)
        else:
            flash("Cotización guardada.")
            return redirect(url_for("crm_cotizacion_editar", cotizacion_id=nuevo_id))

    incoterms, modalidades = opciones_incoterm_modalidad_crm()
    tipos_ingreso_egreso = opciones_tipo_producto_crm()
    clientes = opciones_clientes_cotizacion_crm(
        plazas_permitidas_usuario(), vendedor_forzado_usuario(), desarrollador_forzado_usuario(),
        vendedores_permitidos_usuario(), desarrolladores_permitidos_usuario(),
    )
    contactos = opciones_contactos_cotizacion_crm(
        plazas_permitidas_usuario(), vendedor_forzado_usuario(), desarrollador_forzado_usuario(),
        vendedores_permitidos_usuario(), desarrolladores_permitidos_usuario(),
    )
    nav_groups = agrupar_nav_crm("cotizaciones")
    return render_template(
        "crm_cotizacion_form.html", nav_groups=nav_groups, titulo_pagina="Nueva cotización",
        cotizacion=None, incoterms=incoterms, modalidades=modalidades,
        clientes=clientes, contactos=contactos, lineas=[],
        productos_json=json_para_js([{"id": t["id"], "nombre": t["nombre"], "producto": t["producto"]} for t in tipos_ingreso_egreso]),
        lineas_json=json_para_js([]),
    )


@app.route("/crm/cotizaciones/<int:cotizacion_id>/editar", methods=["GET", "POST"])
@crm_required
def crm_cotizacion_editar(cotizacion_id):
    db = get_db()
    cotizacion = db.execute("SELECT * FROM crm_cotizaciones WHERE id = %s", (cotizacion_id,)).fetchone()
    if cotizacion is None:
        db.close()
        return "No encontrado", 404
    if not usuario_puede_ver_cotizacion(db, cotizacion["cliente_folio"], cotizacion_id):
        db.close()
        return "No encontrado", 404
    tiene_bookings = db.execute(
        "SELECT 1 FROM crm_cotizacion_bookings WHERE cotizacion_id = %s LIMIT 1", (cotizacion_id,)
    ).fetchone() is not None
    db.close()
    estatus_actual = calcular_estatus_cotizacion(cotizacion["estatus"], cotizacion["fecha_vencimiento"], tiene_bookings)
    if estatus_actual in ("ganada", "perdida"):
        flash(f"Esta cotización ya está {estatus_actual} y no se puede editar. Puedes clonarla para crear una nueva.")
        return redirect(url_for("crm_cotizacion_detalle", cotizacion_id=cotizacion_id))

    if request.method == "POST":
        error, _ = guardar_cotizacion_crm(cotizacion_id)
        if error:
            flash(error)
        else:
            flash("Cotización guardada.")
            return redirect(url_for("crm_cotizacion_editar", cotizacion_id=cotizacion_id))

    incoterms, modalidades = opciones_incoterm_modalidad_crm()
    tipos_ingreso_egreso = opciones_tipo_producto_crm()
    clientes = opciones_clientes_cotizacion_crm(
        plazas_permitidas_usuario(), vendedor_forzado_usuario(), desarrollador_forzado_usuario(),
        vendedores_permitidos_usuario(), desarrolladores_permitidos_usuario(),
    )
    contactos = opciones_contactos_cotizacion_crm(
        plazas_permitidas_usuario(), vendedor_forzado_usuario(), desarrollador_forzado_usuario(),
        vendedores_permitidos_usuario(), desarrolladores_permitidos_usuario(),
    )
    lineas = obtener_lineas_cotizacion_crm(cotizacion_id)
    nav_groups = agrupar_nav_crm("cotizaciones")
    return render_template(
        "crm_cotizacion_form.html", nav_groups=nav_groups,
        titulo_pagina=f"Cotización {cotizacion['id_cotizacion']}",
        cotizacion=cotizacion, incoterms=incoterms, modalidades=modalidades,
        clientes=clientes, contactos=contactos, lineas=lineas,
        productos_json=json_para_js([{"id": t["id"], "nombre": t["nombre"], "producto": t["producto"]} for t in tipos_ingreso_egreso]),
        lineas_json=json_para_js(lineas),
    )


@app.route("/crm/cotizaciones/<int:cotizacion_id>/eliminar", methods=["POST"])
@crm_required
def crm_cotizacion_eliminar(cotizacion_id):
    db = get_db()
    if not cotizacion_visible_para_usuario(db, cotizacion_id):
        db.close()
        return "No encontrado", 404
    db.execute("DELETE FROM crm_cotizaciones WHERE id = %s", (cotizacion_id,))
    db.commit()
    db.close()
    return redirect(url_for("crm_seccion", slug="cotizaciones"))


@app.route("/crm/cotizaciones/<int:cotizacion_id>")
@crm_required
def crm_cotizacion_detalle(cotizacion_id):
    documento = construir_documento_cotizacion_crm(cotizacion_id)
    if documento is None:
        flash("Cotización no encontrada.")
        return redirect(url_for("crm_seccion", slug="cotizaciones"))
    nav_groups = agrupar_nav_crm("cotizaciones")
    return render_template(
        "crm_cotizacion_detalle.html", nav_groups=nav_groups,
        titulo_pagina=documento["nombre_cotizacion"] or f"Cotización {documento['id_cotizacion']}",
        doc=documento, cotizacion_id=cotizacion_id,
    )


@app.route("/crm/cotizaciones/<int:cotizacion_id>/solicitud-maritimo/nueva", methods=["GET", "POST"])
@crm_required
def crm_solicitud_maritimo_nueva(cotizacion_id):
    db = get_db()
    cotizacion = db.execute(
        "SELECT id, id_cotizacion, nombre_cotizacion, cliente_folio FROM crm_cotizaciones WHERE id = %s", (cotizacion_id,)
    ).fetchone()
    if cotizacion is None:
        db.close()
        return "No encontrado", 404
    if not usuario_puede_ver_cotizacion(db, cotizacion["cliente_folio"], cotizacion_id):
        db.close()
        return "No encontrado", 404

    if request.method == "POST":
        def campo(nombre, limite=50):
            return (request.form.get(nombre, "") or "").strip()[:limite] or None

        def si_no(nombre):
            v = request.form.get(nombre)
            return True if v == "si" else (False if v == "no" else None)

        dias_libres_raw = request.form.get("fcl_dias_libres_requeridos", "").strip()
        dias_libres = int(dias_libres_raw) if dias_libres_raw.isdigit() else None
        incoterm_id_raw = request.form.get("incoterm_id", "").strip()
        incoterm_id = int(incoterm_id_raw) if incoterm_id_raw else None

        referencia = generar_referencia_solicitud_maritimo(db)
        db.execute("""
            INSERT INTO crm_solicitudes_maritimo_aereo (
                referencia, cotizacion_id, creado_por, importacion_exportacion, incoterm_id,
                tipo_embarque, pais_origen, pais_destino, lugar_recoleccion, puerto_carga,
                puerto_descarga, lugar_entrega, naviera_aerolinea, fcl_numero_tipo_contenedores,
                fcl_dias_libres_requeridos, producto, lcl_air_dimensiones, estibable,
                requiere_inbond_usa, hazmat, carga_reefer, temperatura, requerimientos_especiales,
                agente_a_cotizar, descripcion_material, anexos_notas, propiedad
            ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
        """, (
            referencia, cotizacion_id, session.get("usuario", ""),
            campo("importacion_exportacion"), incoterm_id,
            campo("tipo_embarque"), campo("pais_origen"), campo("pais_destino"),
            campo("lugar_recoleccion"), campo("puerto_carga"), campo("puerto_descarga"),
            campo("lugar_entrega"), campo("naviera_aerolinea"), campo("fcl_numero_tipo_contenedores"),
            dias_libres, campo("producto"), campo("lcl_air_dimensiones"),
            si_no("estibable"), si_no("requiere_inbond_usa"), si_no("hazmat") or False, si_no("carga_reefer"),
            campo("temperatura"),
            # Texto largo sin límite de caracteres.
            (request.form.get("requerimientos_especiales", "") or "").strip() or None,
            campo("agente_a_cotizar"),
            campo("descripcion_material"), (request.form.get("anexos_notas", "") or "").strip() or None,
            campo("propiedad"),
        ))
        db.commit()
        db.close()
        flash(f"Solicitud {referencia} enviada a Pricing.")
        return redirect(url_for("crm_cotizacion_detalle", cotizacion_id=cotizacion_id))

    incoterms = db.execute("SELECT id, nombre FROM crm_incoterms ORDER BY nombre").fetchall()
    db.close()
    nav_groups = agrupar_nav_crm("cotizaciones")
    return render_template(
        "crm_solicitud_maritimo_form.html", nav_groups=nav_groups,
        titulo_pagina="Solicitud a Pricing · Marítimo / Aéreo",
        cotizacion=cotizacion, incoterms=incoterms,
    )


TRANSPORTE_TERRESTRE_TIPOS_EMBARQUE = ["FTLI", "FTLE", "FTL", "LCLI", "LCLE", "LTL"]
# Tipos de embarque permitidos según Importación / Exportación / Doméstico.
TRANSPORTE_TERRESTRE_EMBARQUE_POR_OPERACION = {
    "Importación": ["FTLI", "LCLI"],
    "Exportación": ["FTLE", "LCLE"],
    "Doméstico": ["FTL", "LTL"],
}
TRANSPORTE_TERRESTRE_TIPOS_UNIDAD = [
    "1 TON", "3.5 TON", "Rabón", "DV53' (Single Driver)", "DV53' (Team Drivers)", "Sprinter",
    "Small Straight", "Large Straight (Single Drivers)", "Large Straight (Team Drivers)", "FB53",
]


@app.route("/crm/cotizaciones/<int:cotizacion_id>/solicitud-transporte-terrestre/nueva", methods=["GET", "POST"])
@crm_required
def crm_solicitud_transporte_terrestre_nueva(cotizacion_id):
    db = get_db()
    cotizacion = db.execute(
        "SELECT id, id_cotizacion, nombre_cotizacion, cliente_folio FROM crm_cotizaciones WHERE id = %s", (cotizacion_id,)
    ).fetchone()
    if cotizacion is None:
        db.close()
        return "No encontrado", 404
    if not usuario_puede_ver_cotizacion(db, cotizacion["cliente_folio"], cotizacion_id):
        db.close()
        return "No encontrado", 404

    if request.method == "POST":
        def campo(nombre, limite=100):
            return (request.form.get(nombre, "") or "").strip()[:limite] or None

        def campo_largo(nombre, limite=4000):
            return (request.form.get(nombre, "") or "").strip()[:limite] or None

        def si_no(nombre):
            v = request.form.get(nombre)
            return True if v == "si" else (False if v == "no" else None)

        def fecha_hora(nombre):
            v = (request.form.get(nombre, "") or "").strip()
            return v or None

        directa_transbordo = (request.form.get("directa_transbordo", "") or "").strip()
        hazmat = si_no("hazmat")
        error = None
        operacion = (request.form.get("importacion_exportacion", "") or "").strip()
        if operacion not in TRANSPORTE_TERRESTRE_EMBARQUE_POR_OPERACION:
            error = "Indica si es Importación, Exportación o Doméstico."
        elif (request.form.get("tipo_embarque", "") or "").strip() not in TRANSPORTE_TERRESTRE_EMBARQUE_POR_OPERACION[operacion]:
            error = f"Elige un Tipo de Embarque válido para {operacion}."
        elif (request.form.get("tipo_unidad", "") or "").strip() not in TRANSPORTE_TERRESTRE_TIPOS_UNIDAD:
            error = "Elige el Tipo de Unidad."
        elif directa_transbordo not in ("Directo", "Transbordo"):
            error = "Indica si es Directo o Transbordo."
        elif si_no("hacemos_cruce") is None:
            error = "Indica si hacemos el cruce (Sí o No)."
        elif hazmat is None:
            error = "Indica si es Hazmat (Sí o No)."
        elif hazmat and not campo("confirma_un_material"):
            error = "Captura el UN# del material (es Hazmat)."
        if error:
            db.close()
            flash(error)
            return redirect(url_for("crm_solicitud_transporte_terrestre_nueva", cotizacion_id=cotizacion_id))

        referencia = generar_referencia_solicitud_transporte_terrestre(db)
        solicitud_id = db.execute("""
            INSERT INTO crm_solicitudes_transporte_terrestre (
                referencia, cotizacion_id, creado_por, nombre, correo_solicitante,
                confirma_un_material, importacion_exportacion, tipo_embarque, tipo_unidad,
                codigo_postal_origen, codigo_postal_destino, direccion_origen, direccion_destino,
                direccion_aa, directa_transbordo, hacemos_cruce, hazmat, descripcion_material,
                requisitos_comentarios, fecha_hora_recoleccion, fecha_hora_entrega, hit_ratio
            ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            RETURNING id
        """, (
            referencia, cotizacion_id, session.get("usuario", ""),
            # El nombre siempre arranca con el ID de la cotización
            # (COT-xxxxxxxx) y después lo que agregue el vendedor.
            " ".join(x for x in (cotizacion["id_cotizacion"] or "", campo("nombre") or "") if x)[:100] or None,
            campo("correo_solicitante"),
            campo("confirma_un_material") if hazmat else None, campo("importacion_exportacion"), campo("tipo_embarque"),
            campo("tipo_unidad"), campo("codigo_postal_origen"), campo("codigo_postal_destino"),
            campo_largo("direccion_origen"), campo_largo("direccion_destino"),
            campo("direccion_aa"), directa_transbordo, si_no("hacemos_cruce"),
            hazmat, campo_largo("descripcion_material"),
            campo_largo("requisitos_comentarios"), fecha_hora("fecha_hora_recoleccion"),
            fecha_hora("fecha_hora_entrega"), campo("hit_ratio"),
        )).fetchone()["id"]
        _, errores_archivos = guardar_archivos_transporte_nacional(
            db, solicitud_id, request.files.getlist("archivos"), origen="vendedor", tipo="terrestre",
        )
        db.commit()
        db.close()
        flash(f"Solicitud {referencia} enviada a Transporte Terrestre Internacional.")
        for error_archivo in errores_archivos:
            flash(f"Archivo no adjuntado — {error_archivo}.")
        error_aviso = avisar_nueva_solicitud_transporte_terrestre(solicitud_id)
        if error_aviso:
            flash(f"La solicitud se guardó, pero no se pudo enviar el correo a Pricing ({error_aviso}).")
        return redirect(url_for("crm_cotizacion_detalle", cotizacion_id=cotizacion_id))

    db.close()
    nav_groups = agrupar_nav_crm("cotizaciones")
    return render_template(
        "crm_solicitud_transporte_terrestre_form.html", nav_groups=nav_groups,
        titulo_pagina="Solicitud a Transporte Terrestre Internacional",
        cotizacion=cotizacion, tipos_embarque=TRANSPORTE_TERRESTRE_TIPOS_EMBARQUE,
        embarque_por_operacion=TRANSPORTE_TERRESTRE_EMBARQUE_POR_OPERACION,
        tipos_unidad=TRANSPORTE_TERRESTRE_TIPOS_UNIDAD,
    )


TRANSPORTE_NACIONAL_TIPOS_SERVICIO = ["FTL", "LTL"]
TRANSPORTE_NACIONAL_TIPOS_FTL = ["Sencillo", "Full", "N/A", "53 Dry"]
TRANSPORTE_NACIONAL_UNIDADES = ["3 Ton", "3.5 Ton", "Rabón", "Torton", "Caja de 52", "N/A"]
TRANSPORTE_NACIONAL_PELIGROSO = ["SI", "NO", "N/A"]

# Adjuntos de solicitudes de Transporte Nacional. Vercel no acepta peticiones
# de más de ~4.5 MB, así que el tope por envío es 4 MB.
TN_ARCHIVO_MAX_BYTES = 4 * 1024 * 1024
TN_ARCHIVO_EXTENSIONES = {"pdf", "png", "jpg", "jpeg", "xlsx", "xls", "docx", "doc", "csv", "txt"}


TABLAS_ARCHIVOS_SOLICITUD = {
    "nacional": "crm_solicitudes_transporte_nacional_archivos",
    "terrestre": "crm_solicitudes_transporte_terrestre_archivos",
}


def guardar_archivos_transporte_nacional(db, solicitud_id, archivos, origen="vendedor", tipo="nacional"):
    """Guarda los adjuntos de una solicitud de Transporte Nacional. Regresa
    (guardados, errores) — los inválidos se saltan sin bloquear el resto."""
    guardados, errores, total = 0, [], 0
    for archivo in archivos:
        if not archivo or not archivo.filename:
            continue
        nombre = secure_filename(archivo.filename) or "archivo"
        extension = nombre.rsplit(".", 1)[-1].lower() if "." in nombre else ""
        if extension not in TN_ARCHIVO_EXTENSIONES:
            errores.append(f"{archivo.filename}: tipo de archivo no permitido")
            continue
        contenido = archivo.read()
        total += len(contenido)
        if not contenido:
            continue
        if total > TN_ARCHIVO_MAX_BYTES:
            errores.append(f"{archivo.filename}: supera el límite de 4 MB por envío")
            continue
        tipo_mime = archivo.mimetype or mimetypes.guess_type(nombre)[0] or "application/octet-stream"
        db.execute("""
            INSERT INTO """ + TABLAS_ARCHIVOS_SOLICITUD[tipo] + """ (solicitud_id, nombre_archivo, tipo_mime, contenido, subido_por, origen)
            VALUES (%s, %s, %s, %s, %s, %s)
        """, (solicitud_id, nombre, tipo_mime, contenido, session.get("usuario", ""), origen))
        guardados += 1
    return guardados, errores


def archivos_transporte_nacional(db, solicitud_id, tipo="nacional"):
    return db.execute("""
        SELECT id, nombre_archivo, subido_por, origen, creado_en, octet_length(contenido) AS tamano
        FROM """ + TABLAS_ARCHIVOS_SOLICITUD[tipo] + """
        WHERE solicitud_id = %s
        ORDER BY creado_en
    """, (solicitud_id,)).fetchall()


@app.route("/crm/cotizaciones/<int:cotizacion_id>/solicitud-transporte-nacional/nueva", methods=["GET", "POST"])
@crm_required
def crm_solicitud_transporte_nacional_nueva(cotizacion_id):
    db = get_db()
    cotizacion = db.execute(
        "SELECT id, id_cotizacion, nombre_cotizacion, cliente_folio FROM crm_cotizaciones WHERE id = %s", (cotizacion_id,)
    ).fetchone()
    if cotizacion is None:
        db.close()
        return "No encontrado", 404
    if not usuario_puede_ver_cotizacion(db, cotizacion["cliente_folio"], cotizacion_id):
        db.close()
        return "No encontrado", 404

    if request.method == "POST":
        def campo(nombre, limite=100):
            return (request.form.get(nombre, "") or "").strip()[:limite] or None

        def campo_largo(nombre, limite=4000):
            return (request.form.get(nombre, "") or "").strip()[:limite] or None

        def opcion(nombre, opciones_validas):
            v = (request.form.get(nombre, "") or "").strip()
            return v if v in opciones_validas else None

        peso_raw = (request.form.get("peso", "") or "").strip()
        try:
            peso = float(peso_raw) if peso_raw else None
        except ValueError:
            peso = None

        direccion_origen = campo_largo("direccion_origen")
        cp_origen = campo("cp_origen", limite=10)
        direccion_destino = campo_largo("direccion_destino")
        cp_destino = campo("cp_destino", limite=10)
        tipo_servicio = opcion("tipo_servicio", TRANSPORTE_NACIONAL_TIPOS_SERVICIO)
        peligroso = opcion("peligroso", TRANSPORTE_NACIONAL_PELIGROSO)
        # Medidas lineales solo aplican a LTL; UN# solo a carga peligrosa.
        medidas_lineales = None if tipo_servicio == "FTL" else campo("medidas_lineales", limite=200)
        un = campo("un", limite=50) if peligroso == "SI" else None
        if not (direccion_origen and cp_origen and direccion_destino and cp_destino):
            flash("Faltan campos obligatorios: dirección y CP de origen y destino.")
            return redirect(url_for("crm_solicitud_transporte_nacional_nueva", cotizacion_id=cotizacion_id))
        if peligroso == "SI" and not un:
            flash("Si la carga es peligrosa, el UN# es obligatorio.")
            return redirect(url_for("crm_solicitud_transporte_nacional_nueva", cotizacion_id=cotizacion_id))
        # CP origen/destino: solo números, máximo 7 dígitos.
        if not re.fullmatch(r"\d{1,7}", cp_origen) or not re.fullmatch(r"\d{1,7}", cp_destino):
            flash("El CP de origen y de destino deben ser solo números (máximo 7 dígitos).")
            return redirect(url_for("crm_solicitud_transporte_nacional_nueva", cotizacion_id=cotizacion_id))

        # Evita duplicados por doble/triple clic en "Enviar": se serializan
        # los envíos de la misma cotización y, si ya se guardó una solicitud
        # igual hace menos de 2 minutos, no se crea otra.
        db.execute("SELECT pg_advisory_xact_lock(hashtext('tn_nueva'), %s)", (cotizacion_id,))
        duplicada = db.execute("""
            SELECT referencia FROM crm_solicitudes_transporte_nacional
            WHERE cotizacion_id = %s AND creado_por = %s
              AND cp_origen = %s AND cp_destino = %s
              AND direccion_origen = %s AND direccion_destino = %s
              AND creado_en > now() - interval '2 minutes'
            ORDER BY id DESC LIMIT 1
        """, (cotizacion_id, session.get("usuario", ""), cp_origen, cp_destino, direccion_origen, direccion_destino)).fetchone()
        if duplicada:
            db.rollback()
            db.close()
            flash(f"Esa solicitud ya se había enviado ({duplicada['referencia']}); no se creó otra.")
            return redirect(url_for("crm_cotizacion_detalle", cotizacion_id=cotizacion_id))

        referencia = generar_referencia_solicitud_transporte_nacional(db)
        solicitud_id = db.execute("""
            INSERT INTO crm_solicitudes_transporte_nacional (
                referencia, cotizacion_id, creado_por,
                direccion_origen, cp_origen, direccion_destino, cp_destino,
                tipo_servicio, tipo_ftl, unidad_dedicada, medidas_lineales, peso,
                peligroso, un, requisito_adicional
            ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            RETURNING id
        """, (
            referencia, cotizacion_id, session.get("usuario", ""),
            direccion_origen, cp_origen, direccion_destino, cp_destino,
            tipo_servicio,
            # LTL no lleva Tipo de FTL ni Unidad dedicada.
            None if tipo_servicio == "LTL" else opcion("tipo_ftl", TRANSPORTE_NACIONAL_TIPOS_FTL),
            None if tipo_servicio == "LTL" else opcion("unidad_dedicada", TRANSPORTE_NACIONAL_UNIDADES),
            medidas_lineales, peso,
            peligroso, un,
            campo_largo("requisito_adicional"),
        )).fetchone()["id"]
        _, errores_archivos = guardar_archivos_transporte_nacional(db, solicitud_id, request.files.getlist("archivos"))
        # Operativo por default: entre los marcados como "Pricing Transporte
        # Nacional por default" (hoy solo Laura Chávez), el que tenga menos
        # solicitudes pendientes — así, si en el futuro hay más, se reparten.
        db.execute("""
            UPDATE crm_solicitudes_transporte_nacional SET operativo_asignado_id = (
                SELECT co.id FROM catalogo_operativos co
                WHERE co.activo AND co.default_transporte_nacional
                ORDER BY (SELECT count(*) FROM crm_solicitudes_transporte_nacional x
                          WHERE x.operativo_asignado_id = co.id AND x.estado IN ('Solicitud', 'En proceso')), co.id
                LIMIT 1
            )
            WHERE id = %s AND operativo_asignado_id IS NULL
        """, (solicitud_id,))
        db.commit()
        db.close()
        flash(f"Solicitud {referencia} enviada a Transporte Nacional.")
        error_aviso = avisar_nueva_solicitud_transporte_nacional(solicitud_id)
        if error_aviso:
            flash(f"La solicitud se guardó, pero no se pudo enviar el correo a Pricing ({error_aviso}).")
        for error in errores_archivos:
            flash(f"Archivo no adjuntado — {error}.")
        return redirect(url_for("crm_cotizacion_detalle", cotizacion_id=cotizacion_id))

    db.close()
    nav_groups = agrupar_nav_crm("cotizaciones")
    return render_template(
        "crm_solicitud_transporte_nacional_form.html", nav_groups=nav_groups,
        titulo_pagina="Solicitud a Transporte Nacional",
        cotizacion=cotizacion,
        tipos_servicio=TRANSPORTE_NACIONAL_TIPOS_SERVICIO, tipos_ftl=TRANSPORTE_NACIONAL_TIPOS_FTL,
        unidades=TRANSPORTE_NACIONAL_UNIDADES, opciones_peligroso=TRANSPORTE_NACIONAL_PELIGROSO,
    )


ESTADOS_SOLICITUD_PRICING = ["Solicitud", "En proceso", "Cotizado", "Rechazada"]
# Al guardar una respuesta hay que llegar a una decisión final: no se puede
# dejar la solicitud en "Solicitud" ni "En proceso" desde este formulario.
ESTADOS_FINALES_PRICING = ["Cotizado", "Rechazada"]

PRICING_IDIOMAS = {"es", "en"}
PRICING_TEXTOS = {
    "es": {
        "lang": "es",
        "slogan": "Pricing · Solicitud Marítimo / Aéreo",
        "generado": "Generado", "pidio": "Pidió", "fecha": "Fecha", "operativo_asignado": "Operativo asignado",
        "ruta_modalidad": "RUTA Y MODALIDAD", "tipo": "TIPO", "incoterm": "INCOTERM", "origen": "ORIGEN",
        "destino": "DESTINO", "lugar_recoleccion": "LUGAR DE RECOLECCIÓN", "lugar_entrega": "LUGAR DE ENTREGA",
        "naviera_aerolinea": "NAVIERA / AEROLÍNEA",
        "carga": "CARGA", "producto": "PRODUCTO", "contenedores": "CONTENEDORES",
        "dias_libres": "DÍAS LIBRES REQUERIDOS", "dimensiones": "DIMENSIONES LCL / AÉREO",
        "estibable": "ESTIBABLE", "inbond_usa": "INBOND USA", "hazmat": "HAZMAT", "reefer": "REEFER",
        "si": "Sí", "no": "No",
        "descripcion_material": "Descripción del material:",
        "otros_datos": "OTROS DATOS", "agente_a_cotizar": "Agente a cotizar:", "propiedad": "Propiedad:",
        "requerimientos_especiales": "Requerimientos especiales:", "anexos_notas": "Anexos / notas:",
        "respuesta_pricing": "RESPUESTA DE PRICING", "respuestas_pricing": "RESPUESTAS DE PRICING",
        "sin_respuesta": "Sin respuesta todavía.", "pricing_generico": "Pricing",
        "sin_cotizacion": "Sin cotización asociada (fue eliminada o la solicitud se creó suelta).",
        "pie": "AV2 Logistics · Documento generado desde Pricing para uso interno / envío al cliente.",
        "regresar": "Regresar", "descargar_pdf": "Descargar PDF", "vista_previa_de": "Vista previa de",
    },
    "en": {
        "lang": "en",
        "slogan": "Pricing · Ocean / Air Request",
        "generado": "Generated", "pidio": "Requested by", "fecha": "Date",
        "operativo_asignado": "Assigned operator",
        "ruta_modalidad": "ROUTE AND MODE", "tipo": "TYPE", "incoterm": "INCOTERM", "origen": "ORIGIN",
        "destino": "DESTINATION", "lugar_recoleccion": "PICKUP LOCATION", "lugar_entrega": "DELIVERY LOCATION",
        "naviera_aerolinea": "CARRIER / AIRLINE",
        "carga": "CARGO", "producto": "PRODUCT", "contenedores": "CONTAINERS",
        "dias_libres": "FREE DAYS REQUIRED", "dimensiones": "LCL / AIR DIMENSIONS",
        "estibable": "STACKABLE", "inbond_usa": "US INBOND", "hazmat": "HAZMAT", "reefer": "REEFER",
        "si": "Yes", "no": "No",
        "descripcion_material": "Material description:",
        "otros_datos": "OTHER DETAILS", "agente_a_cotizar": "Agent to quote:", "propiedad": "Ownership:",
        "requerimientos_especiales": "Special requirements:", "anexos_notas": "Attachments / notes:",
        "respuesta_pricing": "PRICING RESPONSE", "respuestas_pricing": "PRICING RESPONSES",
        "sin_respuesta": "No response yet.", "pricing_generico": "Pricing",
        "sin_cotizacion": "No linked quote (it was deleted, or the request was created standalone).",
        "pie": "AV2 Logistics · Document generated from Pricing for internal use / sending to the client.",
        "regresar": "Back", "descargar_pdf": "Download PDF", "vista_previa_de": "Preview of",
    },
}


@app.route("/pricing")
@pricing_required
def pricing():
    # Filtro de Mes (fecha de creación, hora del centro de México; default:
    # mes en curso) y Solicitada por — mismo tablero que Transporte Nacional
    # y Terrestre Internacional (plantilla _tablero_pricing.html).
    hoy = datetime.now(TZ_LOCAL).date()
    mes_actual = hoy.strftime("%Y-%m")
    meses_opciones = [o for o in opciones_mes() if o["value"] <= mes_actual][::-1]
    mes_seleccionado = request.args.get("mes", "").strip()
    if mes_seleccionado not in {o["value"] for o in meses_opciones}:
        mes_seleccionado = mes_actual
    anio_sel, mes_num_sel = (int(x) for x in mes_seleccionado.split("-"))
    fecha_inicio_mes = date(anio_sel, mes_num_sel, 1)
    fecha_fin_mes_excl = date(anio_sel + (mes_num_sel == 12), mes_num_sel % 12 + 1, 1)
    db = get_db()
    filas = db.execute("""
        SELECT
            s.id, s.referencia, s.tipo_embarque, s.fecha_creacion, s.estado, s.creado_por, s.creado_en,
            co.id AS cotizacion_id, co.id_cotizacion, co.estatus AS cotizacion_estatus,
            co.fecha_vencimiento AS cotizacion_fecha_vencimiento,
            ac.razon_social AS cliente_nombre,
            op.nombre_operativo AS operativo_asignado,
            EXISTS (SELECT 1 FROM crm_cotizacion_bookings cb WHERE cb.cotizacion_id = co.id) AS cotizacion_tiene_booking
        FROM crm_solicitudes_maritimo_aereo s
        LEFT JOIN crm_cotizaciones co ON co.id = s.cotizacion_id
        LEFT JOIN asignacion_de_clientes ac ON ac.folio = co.cliente_folio
        LEFT JOIN catalogo_operativos op ON op.id = s.operativo_asignado_id
        WHERE (s.creado_en AT TIME ZONE 'America/Mexico_City') >= %s
          AND (s.creado_en AT TIME ZONE 'America/Mexico_City') < %s
        -- Pendientes (Solicitud y En proceso) juntas y por fecha: antes una
        -- "En proceso" se iba al final de todas las "Solicitud" y parecía
        -- que había desaparecido al asignarle operativo.
        ORDER BY (s.estado IN ('Solicitud', 'En proceso')) DESC, s.creado_en DESC
    """, (fecha_inicio_mes, fecha_fin_mes_excl)).fetchall()
    db.close()
    filas = agregar_estatus_cotizacion_solicitudes(filas)
    for f in filas:
        f["grupo"] = (
            "por_cotizar" if f["estado"] in ("Solicitud", "En proceso")
            else {"Cotizado": "cotizada", "Rechazada": "rechazada"}.get(f["estado"], "otro")
        )
        f["tipo_clave"] = {"Marítimo": "maritimo", "Aéreo": "aereo"}.get(f["tipo_embarque"] or "", "otro")

    # Estadístico por usuario (mes elegido, antes de filtrar por solicitante).
    columnas_estadistico = [
        ("por_cotizar", "Por cotizar"), ("cotizada", "Cotizadas"), ("rechazada", "Rechazadas"),
        ("maritimo", "Marítimo"), ("aereo", "Aéreo"), ("vigente", "Vigentes"), ("ganada", "Ganadas"), ("perdida", "Perdidas"),
    ]
    estadistico = {}
    for f in filas:
        u = estadistico.setdefault(f["creado_por"] or "—", {"usuario": f["creado_por"] or "—", "total": 0, **{k: 0 for k, _ in columnas_estadistico}})
        u["total"] += 1
        for clave in (f["grupo"], f["tipo_clave"], f.get("cotizacion_estatus_actual")):
            if clave in u and clave not in ("usuario", "total"):
                u[clave] += 1
    estadistico_usuarios = sorted(estadistico.values(), key=lambda u: (-u["total"], u["usuario"].lower()))

    solicitantes = sorted({f["creado_por"] for f in filas if f["creado_por"]}, key=str.lower)
    solicitante = request.args.get("solicitante", "").strip()
    if solicitante not in solicitantes:
        solicitante = ""
    if solicitante:
        filas = [f for f in filas if f["creado_por"] == solicitante]

    def contar(cond):
        return sum(1 for f in filas if cond(f))
    tarjetas = [
        ("", "Solicitudes", "", len(filas)),
        ("grupo:por_cotizar", "Por cotizar", "pendiente", contar(lambda f: f["grupo"] == "por_cotizar")),
        ("grupo:cotizada", "Cotizadas", "cotizada", contar(lambda f: f["grupo"] == "cotizada")),
        ("grupo:rechazada", "Rechazadas", "perdida", contar(lambda f: f["grupo"] == "rechazada")),
        ("tipo:maritimo", "Marítimo", "", contar(lambda f: f["tipo_clave"] == "maritimo")),
        ("tipo:aereo", "Aéreo", "", contar(lambda f: f["tipo_clave"] == "aereo")),
        ("resultado:vigente", "Vigentes", "vigente", contar(lambda f: f.get("cotizacion_estatus_actual") == "vigente")),
        ("resultado:ganada", "Ganadas", "ganada", contar(lambda f: f.get("cotizacion_estatus_actual") == "ganada")),
        ("resultado:perdida", "Perdidas", "perdida", contar(lambda f: f.get("cotizacion_estatus_actual") == "perdida")),
    ]
    return render_template(
        "pricing.html", filas=filas, tarjetas=tarjetas, endpoint_bandeja="pricing",
        meses_opciones=meses_opciones, mes_seleccionado=mes_seleccionado,
        solicitantes=solicitantes, solicitante=solicitante,
        estadistico_usuarios=estadistico_usuarios, columnas_estadistico=columnas_estadistico,
    )


@app.route("/pricing/exportar", methods=["POST"])
@pricing_required
def pricing_exportar():
    """Excel de las solicitudes Marítimo / Aéreo que el usuario está viendo
    en la bandeja de Pricing con sus filtros (mes, solicitante, tarjeta o
    estatus): la página manda los ids de las filas filtradas, de todas las
    hojas."""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter
    ids = [int(x) for x in (request.form.get("ids", "") or "").split(",") if x.strip().isdigit()][:5000]
    if not ids:
        flash("No hay solicitudes para exportar con los filtros actuales.")
        return redirect(url_for("pricing"))
    db = get_db()
    filas = db.execute("""
        SELECT s.id, s.referencia, s.tipo_embarque, s.estado, s.creado_por, s.creado_en, s.respondido_en, s.respondido_por,
               s.importacion_exportacion, s.pais_origen, s.pais_destino, s.puerto_carga, s.puerto_descarga,
               op.nombre_operativo AS operativo,
               co.id AS cotizacion_id, co.id_cotizacion, co.estatus AS cotizacion_estatus,
               co.fecha_vencimiento AS cotizacion_fecha_vencimiento, ac.razon_social AS cliente_nombre,
               EXISTS (SELECT 1 FROM crm_cotizacion_bookings cb WHERE cb.cotizacion_id = co.id) AS cotizacion_tiene_booking
        FROM crm_solicitudes_maritimo_aereo s
        LEFT JOIN catalogo_operativos op ON op.id = s.operativo_asignado_id
        LEFT JOIN crm_cotizaciones co ON co.id = s.cotizacion_id
        LEFT JOIN asignacion_de_clientes ac ON ac.folio = co.cliente_folio
        WHERE s.id = ANY(%s)
        ORDER BY (s.estado IN ('Solicitud', 'En proceso')) DESC, s.creado_en DESC
    """, (ids,)).fetchall()
    db.close()
    filas = agregar_estatus_cotizacion_solicitudes(filas)

    wb = Workbook()
    ws = wb.active
    ws.title = "Pricing Marítimo-Aéreo"
    encabezados = [
        "Referencia", "Cotización", "Cliente", "Tipo", "Impo / Expo", "Origen", "Destino", "Solicitó",
        "Fecha de solicitud", "Operativo asignado", "Estado", "Respondió", "Fecha de respuesta",
        "Horas de respuesta", "Estatus de la cotización",
    ]
    ws.append(encabezados)
    for c in ws[1]:
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = PatternFill("solid", fgColor="111827")
        c.alignment = Alignment(vertical="center", wrap_text=True)
    estatus_txt = {"vigente": "Vigente", "vencido": "Vencido", "ganada": "Ganada", "perdida": "Perdida"}

    def fecha_local(v):
        return v.astimezone(TZ_LOCAL).replace(tzinfo=None) if v else None

    for f in filas:
        horas = round((f["respondido_en"] - f["creado_en"]).total_seconds() / 3600, 1) if f["respondido_en"] and f["creado_en"] else None
        ws.append([
            f["referencia"], f["id_cotizacion"], f["cliente_nombre"], f["tipo_embarque"], f["importacion_exportacion"],
            " · ".join(x for x in (f["puerto_carga"], f["pais_origen"]) if x) or None,
            " · ".join(x for x in (f["puerto_descarga"], f["pais_destino"]) if x) or None,
            nombre_usuario(f["creado_por"]) if f["creado_por"] else None,
            fecha_local(f["creado_en"]), f["operativo"] or "Sin asignar", f["estado"],
            nombre_usuario(f["respondido_por"]) if f["respondido_por"] else None,
            fecha_local(f["respondido_en"]), horas,
            estatus_txt.get(f.get("cotizacion_estatus_actual"), "Sin cotización"),
        ])
    for fila in ws.iter_rows(min_row=2):
        for idx in (8, 12):
            if fila[idx].value:
                fila[idx].number_format = "dd/mm/yyyy hh:mm"
    anchos = [12, 15, 34, 10, 12, 26, 26, 22, 17, 20, 12, 22, 17, 11, 16]
    for i, w in enumerate(anchos, start=1):
        ws.column_dimensions[get_column_letter(i)].width = w
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = ws.dimensions

    buffer = io.BytesIO()
    wb.save(buffer)
    buffer.seek(0)
    mes = (request.form.get("mes", "") or "").strip()[:7]
    return send_file(
        buffer, as_attachment=True,
        download_name=f"Pricing_Maritimo_Aereo_{mes or datetime.now(TZ_LOCAL).strftime('%Y-%m')}.xlsx",
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


def _operativos_pricing_activos(db, incluir_id=None):
    return db.execute("""
        SELECT co.id, co.nombre_operativo
        FROM catalogo_operativos co
        LEFT JOIN app_user_permissions p ON p.user_id = co.user_id
        WHERE co.activo = true
          AND (coalesce(p.es_admin, false) OR coalesce(p.puede_pricing, false) OR co.id = %s)
        ORDER BY co.nombre_operativo
    """, (incluir_id,)).fetchall()


@app.route("/pricing/estatus-operativos")
@pricing_required
def pricing_estatus_operativos():
    """Pricing → Estatus de operativos: carga, tiempos de respuesta y estados
    de las solicitudes Marítimo / Aéreo por operativo asignado, más la cola
    de pendientes (antigüedad, sin asignar, ya cerrables) y el mes anterior
    para comparar."""
    import statistics
    hoy = datetime.now(TZ_LOCAL).date()
    mes_actual = hoy.strftime("%Y-%m")
    meses_opciones = [o for o in opciones_mes() if o["value"] <= mes_actual][::-1]
    mes_sel = request.args.get("mes", "").strip()
    if mes_sel not in {o["value"] for o in meses_opciones}:
        mes_sel = mes_actual
    tipo_sel = request.args.get("tipo", "").strip()
    if tipo_sel not in ("Marítimo", "Aéreo"):
        tipo_sel = ""
    anio, mes = (int(x) for x in mes_sel.split("-"))
    ini = date(anio, mes, 1)
    fin_excl = date(anio + (mes == 12), mes % 12 + 1, 1)
    ini_ant = date(anio - (mes == 1), (mes - 2) % 12 + 1, 1)

    db = get_db()
    filas = db.execute("""
        SELECT s.id, s.referencia, s.tipo_embarque, s.estado, s.creado_por, s.creado_en, s.respondido_en,
               s.operativo_asignado_id, op.nombre_operativo AS operativo,
               co.id AS cotizacion_id, co.id_cotizacion, co.estatus AS cotizacion_estatus,
               co.fecha_vencimiento AS cotizacion_fecha_vencimiento, ac.razon_social AS cliente_nombre,
               EXISTS (SELECT 1 FROM crm_cotizacion_bookings cb WHERE cb.cotizacion_id = co.id) AS cotizacion_tiene_booking
        FROM crm_solicitudes_maritimo_aereo s
        LEFT JOIN catalogo_operativos op ON op.id = s.operativo_asignado_id
        LEFT JOIN crm_cotizaciones co ON co.id = s.cotizacion_id
        LEFT JOIN asignacion_de_clientes ac ON ac.folio = co.cliente_folio
        WHERE ((s.creado_en AT TIME ZONE 'America/Mexico_City') >= %s AND (s.creado_en AT TIME ZONE 'America/Mexico_City') < %s)
           OR s.estado IN ('Solicitud', 'En proceso')
    """, (ini_ant, fin_excl)).fetchall()
    operativos = _operativos_pricing_activos(db)
    db.close()
    filas = agregar_estatus_cotizacion_solicitudes(filas)
    if tipo_sel:
        filas = [f for f in filas if f["tipo_embarque"] == tipo_sel]
    ahora = datetime.now(TZ_LOCAL)
    for f in filas:
        f["pendiente"] = f["estado"] in ("Solicitud", "En proceso")
        f["horas_resp"] = (f["respondido_en"] - f["creado_en"]).total_seconds() / 3600 if f["respondido_en"] and f["creado_en"] else None
        f["horas_abierta"] = (ahora - f["creado_en"]).total_seconds() / 3600 if f["creado_en"] else 0
        f["dia"] = f["creado_en"].astimezone(TZ_LOCAL).date() if f["creado_en"] else None
        f["operativo_txt"] = f["operativo"] or "Sin asignar"

    def resumen(grupo):
        cot = [f for f in grupo if f["estado"] == "Cotizado"]
        horas = [f["horas_resp"] for f in cot if f["horas_resp"] is not None]
        en24 = sum(1 for h in horas if h <= 24)
        gan = sum(1 for f in grupo if f.get("cotizacion_estatus_actual") == "ganada")
        return {
            "asignadas": len(grupo),
            "pendientes": sum(1 for f in grupo if f["pendiente"]),
            "pend_24": sum(1 for f in grupo if f["pendiente"] and f["horas_abierta"] > 24),
            "cotizadas": len(cot),
            "rechazadas": sum(1 for f in grupo if f["estado"] == "Rechazada"),
            "mediana": round(statistics.median(horas), 1) if horas else None,
            "en24": en24, "pct24": round(en24 * 100 / len(cot)) if cot else None,
            "maritimo": sum(1 for f in grupo if f["tipo_embarque"] == "Marítimo"),
            "aereo": sum(1 for f in grupo if f["tipo_embarque"] == "Aéreo"),
            "ganadas": gan,
            "perdidas": sum(1 for f in grupo if f.get("cotizacion_estatus_actual") == "perdida"),
            "cierre": round(gan * 100 / len(cot)) if cot else None,
        }

    def por_operativo(grupo):
        nombres = sorted({f["operativo_txt"] for f in grupo}, key=lambda n: (n == "Sin asignar", n.lower()))
        return [{"operativo": n, **resumen([f for f in grupo if f["operativo_txt"] == n])} for n in nombres]

    del_mes = [f for f in filas if f["dia"] and ini <= f["dia"] < fin_excl]
    del_ant = [f for f in filas if f["dia"] and ini_ant <= f["dia"] < ini]
    pendientes = sorted([f for f in filas if f["pendiente"]], key=lambda f: f["creado_en"])
    total_mes = resumen(del_mes)

    rangos = [("Hasta 24 h", 0, 24), ("1 a 3 días", 24, 72), ("3 a 7 días", 72, 168), ("7 a 30 días", 168, 720), ("Más de 30 días", 720, 10 ** 9)]
    antiguedad = [{"etiqueta": e, "n": sum(1 for f in pendientes if a < f["horas_abierta"] <= b or (a == 0 and f["horas_abierta"] <= b))} for e, a, b in rangos]
    max_rango = max([r["n"] for r in antiguedad] + [1])
    for r in antiguedad:
        r["pct"] = round(r["n"] * 100 / max_rango)
    cerrables = [f for f in pendientes if f.get("cotizacion_estatus_actual") in ("ganada", "perdida")]
    # "Sin asignar" no se filtra por mes: cuenta TODO lo pendiente sin
    # operativo, de cualquier fecha (igual que la lista de pendientes y el
    # indicador de arriba); los operativos sí se ven por el mes elegido.
    tabla_mes = [r for r in por_operativo(del_mes) if r["operativo"] != "Sin asignar"]
    sin_asignar = [f for f in pendientes if not f["operativo_asignado_id"]]
    if sin_asignar:
        tabla_mes.append({"operativo": "Sin asignar", "todas_las_fechas": True, **resumen(sin_asignar)})
    for f in pendientes:
        f["dias"] = int(f["horas_abierta"] // 24)

    etiqueta_mes = {o["value"]: o["label"] for o in opciones_mes()}
    return render_template(
        "pricing_estatus_operativos.html",
        meses_opciones=meses_opciones, mes_sel=mes_sel, tipo_sel=tipo_sel,
        etiqueta_mes=etiqueta_mes.get(mes_sel, mes_sel), etiqueta_ant=etiqueta_mes.get(ini_ant.strftime("%Y-%m"), ""),
        total_mes=total_mes, tabla_mes=tabla_mes, tabla_ant=[r for r in por_operativo(del_ant) if r["operativo"] != "Sin asignar"],
        pendientes=pendientes, pendientes_sin_asignar=sum(1 for f in pendientes if not f["operativo_asignado_id"]),
        pendientes_24=sum(1 for f in pendientes if f["horas_abierta"] > 24),
        antiguedad=antiguedad, cerrables=cerrables, operativos=operativos,
    )


@app.route("/pricing/<int:solicitud_id>/asignar", methods=["POST"])
@pricing_required
def pricing_asignar_operativo(solicitud_id):
    """Asigna (o quita) el operativo de una solicitud sin cambiar su estado:
    para que lo pendiente tenga dueño antes de contestarse."""
    raw = (request.form.get("operativo_asignado_id", "") or "").strip()
    db = get_db()
    validos = {o["id"] for o in _operativos_pricing_activos(db)}
    operativo_id = int(raw) if raw.isdigit() and int(raw) in validos else None
    db.execute("UPDATE crm_solicitudes_maritimo_aereo SET operativo_asignado_id = %s WHERE id = %s", (operativo_id, solicitud_id))
    db.commit()
    db.close()
    flash("Operativo asignado." if operativo_id else "Se quitó el operativo asignado.")
    destino = request.form.get("volver", "")
    return redirect(destino if destino.startswith("/pricing") else url_for("pricing_estatus_operativos"))


@app.route("/pricing/<int:solicitud_id>/estado", methods=["POST"])
@pricing_required
def pricing_cambiar_estado(solicitud_id):
    """Cambia solo el estado de la solicitud (sin escribir respuesta) desde
    el detalle. Al pasar a Cotizado/Rechazada registra quién y cuándo (si no
    lo tenía); al regresarla a Solicitud/En proceso limpia esa fecha para que
    vuelva a contar como pendiente en Estatus de operativos."""
    estado = (request.form.get("estado", "") or "").strip()
    destino = request.form.get("volver", "")
    destino = destino if destino.startswith("/pricing") else url_for("pricing_detalle", solicitud_id=solicitud_id)
    if estado not in ESTADOS_SOLICITUD_PRICING:
        flash("Elige un estado válido.")
        return redirect(destino)
    db = get_db()
    if estado in ESTADOS_FINALES_PRICING:
        db.execute("""
            UPDATE crm_solicitudes_maritimo_aereo
            SET estado = %s,
                respondido_en = CASE WHEN estado IN ('Cotizado', 'Rechazada') AND respondido_en IS NOT NULL THEN respondido_en ELSE now() END,
                respondido_por = CASE WHEN estado IN ('Cotizado', 'Rechazada') AND respondido_por IS NOT NULL THEN respondido_por ELSE %s END
            WHERE id = %s
        """, (estado, session.get("usuario", ""), solicitud_id))
    else:
        db.execute(
            "UPDATE crm_solicitudes_maritimo_aereo SET estado = %s, respondido_en = NULL WHERE id = %s",
            (estado, solicitud_id),
        )
    db.commit()
    db.close()
    flash(f"Estado cambiado a {estado}.")
    return redirect(destino)


@app.route("/pricing/asignar-varias", methods=["POST"])
@pricing_required
def pricing_asignar_operativo_varias():
    """Asigna (o quita) el mismo operativo a varias solicitudes pendientes
    seleccionadas en Estatus de operativos. Solo toca solicitudes todavía
    pendientes y nunca cambia su estado."""
    ids = [int(x) for x in request.form.getlist("solicitud_id") if x.isdigit()][:500]
    raw = (request.form.get("operativo_asignado_id", "") or "").strip()
    destino = request.form.get("volver", "")
    destino = destino if destino.startswith("/pricing") else url_for("pricing_estatus_operativos")
    if not ids:
        flash("Selecciona al menos una solicitud.")
        return redirect(destino)
    db = get_db()
    operativos = {o["id"]: o["nombre_operativo"] for o in _operativos_pricing_activos(db)}
    operativo_id = int(raw) if raw.isdigit() and int(raw) in operativos else None
    if raw and operativo_id is None:
        db.close()
        flash("Elige un operativo válido.")
        return redirect(destino)
    n = db.execute(
        "UPDATE crm_solicitudes_maritimo_aereo SET operativo_asignado_id = %s "
        "WHERE id = ANY(%s) AND estado IN ('Solicitud', 'En proceso')",
        (operativo_id, ids),
    ).rowcount
    db.commit()
    db.close()
    flash(f"{n} solicitud(es) asignada(s) a {operativos[operativo_id]}." if operativo_id else f"Se quitó el operativo a {n} solicitud(es).")
    return redirect(destino)


@app.route("/pricing/<int:solicitud_id>")
@pricing_required
def pricing_detalle(solicitud_id):
    db = get_db()
    fila = db.execute("""
        SELECT
            s.*,
            co.id AS cotizacion_id, co.id_cotizacion,
            ac.razon_social AS cliente_nombre,
            i.nombre AS incoterm_nombre
        FROM crm_solicitudes_maritimo_aereo s
        LEFT JOIN crm_cotizaciones co ON co.id = s.cotizacion_id
        LEFT JOIN asignacion_de_clientes ac ON ac.folio = co.cliente_folio
        LEFT JOIN crm_incoterms i ON i.id = s.incoterm_id
        WHERE s.id = %s
    """, (solicitud_id,)).fetchone()
    if fila is None:
        db.close()
        flash("Solicitud no encontrada.")
        return redirect(url_for("pricing"))
    operativos = db.execute("""
        SELECT co.id, co.nombre_operativo
        FROM catalogo_operativos co
        LEFT JOIN app_user_permissions p ON p.user_id = co.user_id
        WHERE co.activo = true
          AND (coalesce(p.es_admin, false) OR coalesce(p.puede_pricing, false) OR co.id = %s)
        ORDER BY co.nombre_operativo
    """, (fila["operativo_asignado_id"],)).fetchall()
    respuestas = db.execute("""
        SELECT id, respuesta, respondido_por, creado_en
        FROM crm_solicitudes_pricing_respuestas
        WHERE solicitud_id = %s
        ORDER BY creado_en DESC
    """, (solicitud_id,)).fetchall()
    db.close()
    return render_template(
        "pricing_detalle.html", fila=fila, estados=ESTADOS_FINALES_PRICING, estados_todos=ESTADOS_SOLICITUD_PRICING, operativos=operativos,
        respuestas=respuestas,
    )


@app.route("/pricing/<int:solicitud_id>/responder", methods=["POST"])
@pricing_required
def pricing_responder(solicitud_id):
    estado = request.form.get("estado", "").strip()
    if estado not in ESTADOS_FINALES_PRICING:
        flash("Elige Cotizado o Rechazada para guardar la respuesta.")
        return redirect(url_for("pricing_detalle", solicitud_id=solicitud_id))
    respuesta = (request.form.get("respuesta_pricing", "") or "").strip()[:4000] or None
    operativo_raw = (request.form.get("operativo_asignado_id", "") or "").strip()
    operativo_id = int(operativo_raw) if operativo_raw.isdigit() else None
    usuario = session.get("usuario", "")

    db = get_db()
    db.execute("""
        UPDATE crm_solicitudes_maritimo_aereo
        SET estado = %s, respuesta_pricing = %s, respondido_por = %s, respondido_en = now(),
            operativo_asignado_id = %s
        WHERE id = %s
    """, (estado, respuesta, usuario, operativo_id, solicitud_id))
    if respuesta:
        db.execute("""
            INSERT INTO crm_solicitudes_pricing_respuestas (solicitud_id, respuesta, respondido_por)
            VALUES (%s, %s, %s)
        """, (solicitud_id, respuesta, usuario))
    db.commit()
    db.close()
    flash("Solicitud actualizada.")
    return redirect(url_for("pricing_detalle", solicitud_id=solicitud_id))


def puede_ver_solicitud_pricing(db, fila):
    """True si el usuario en sesión puede ver esta solicitud: es de Pricing,
    o tiene acceso al CRM y puede ver la cotización de la que salió (mismo
    criterio de plazas que el resto del CRM)."""
    if usuario_puede_pricing():
        return True
    if not usuario_puede_ver_crm():
        return False
    if not fila["cotizacion_id"]:
        return False
    return cotizacion_visible_para_usuario(db, fila["cotizacion_id"])


@app.route("/pricing/<int:solicitud_id>/pdf")
@login_required
def pricing_pdf(solicitud_id):
    db = get_db()
    fila = db.execute("""
        SELECT
            s.*,
            co.id AS cotizacion_id, co.id_cotizacion,
            ac.razon_social AS cliente_nombre,
            i.nombre AS incoterm_nombre
        FROM crm_solicitudes_maritimo_aereo s
        LEFT JOIN crm_cotizaciones co ON co.id = s.cotizacion_id
        LEFT JOIN asignacion_de_clientes ac ON ac.folio = co.cliente_folio
        LEFT JOIN crm_incoterms i ON i.id = s.incoterm_id
        WHERE s.id = %s
    """, (solicitud_id,)).fetchone()
    if fila is None or not puede_ver_solicitud_pricing(db, fila):
        db.close()
        flash("Solicitud no encontrada.")
        return redirect(url_for(primera_pagina_permitida()))
    operativo = None
    if fila["operativo_asignado_id"]:
        operativo = db.execute(
            "SELECT nombre_operativo FROM catalogo_operativos WHERE id = %s", (fila["operativo_asignado_id"],)
        ).fetchone()
    respuestas = db.execute("""
        SELECT respuesta, respondido_por, creado_en
        FROM crm_solicitudes_pricing_respuestas
        WHERE solicitud_id = %s
        ORDER BY creado_en ASC
    """, (solicitud_id,)).fetchall()
    db.close()
    idioma = request.args.get("idioma", "es")
    if idioma not in PRICING_IDIOMAS:
        idioma = "es"

    html = render_template(
        "pricing_pdf.html", fila=fila, operativo=operativo["nombre_operativo"] if operativo else None,
        respuestas=respuestas, generado_en=datetime.now(TZ_LOCAL), idioma=idioma, t=PRICING_TEXTOS[idioma],
    )
    buffer = io.BytesIO()
    resultado = pisa.CreatePDF(src=html, dest=buffer, encoding="utf-8")
    if resultado.err:
        flash("No se pudo generar el PDF de la solicitud.")
        return redirect(url_for("pricing_detalle", solicitud_id=solicitud_id))
    buffer.seek(0)
    return send_file(
        buffer, as_attachment=request.args.get("descargar") == "1",
        download_name=f"{fila['referencia']}.pdf", mimetype="application/pdf",
    )


@app.route("/pricing/<int:solicitud_id>/ver")
@login_required
def pricing_ver(solicitud_id):
    """Pantalla intermedia para revisar el PDF de una solicitud (visor +
    botón de descarga explícito) antes de que el vendedor decida guardarlo.
    Marca la solicitud como vista, lo que le quita el aviso de "Nuevo" que
    ve el vendedor en la cotización cuando Pricing responde."""
    db = get_db()
    fila = db.execute(
        "SELECT id, referencia, cotizacion_id FROM crm_solicitudes_maritimo_aereo WHERE id = %s",
        (solicitud_id,),
    ).fetchone()
    if fila is None or not puede_ver_solicitud_pricing(db, fila):
        db.close()
        flash("Solicitud no encontrada.")
        return redirect(url_for(primera_pagina_permitida()))
    db.execute(
        "UPDATE crm_solicitudes_maritimo_aereo SET visto_por_vendedor_en = now() WHERE id = %s",
        (solicitud_id,),
    )
    db.commit()
    db.close()
    idioma = request.args.get("idioma", "es")
    if idioma not in PRICING_IDIOMAS:
        idioma = "es"
    return render_template("pricing_pdf_ver.html", fila=fila, idioma=idioma, t=PRICING_TEXTOS[idioma])


# Estados de Terrestre Internacional: "Por Cotizar" al llegar, "Cotización en
# curso" en cuanto Pricing la abre (automático); los demás los elige el
# operativo al responder.
TTI_POR_COTIZAR = "Por Cotizar"
TTI_EN_CURSO = "Cotización en curso"
ESTADOS_SOLICITUD_TRANSPORTE_TERRESTRE = [TTI_POR_COTIZAR, TTI_EN_CURSO, "Cotizada", "Información Faltante", "Rechazada"]
# Igual que con Pricing: al guardar una respuesta hay que llegar a una
# decisión final, no se puede dejar la solicitud en "Solicitud" ni "En proceso".
ESTADOS_FINALES_TRANSPORTE_TERRESTRE = ["Cotizada", "Información Faltante", "Rechazada"]

TRANSPORTE_TERRESTRE_TEXTOS = {
    "es": {
        "lang": "es",
        "slogan": "Transporte Terrestre Internacional · Solicitud",
        "generado": "Generado", "pidio": "Pidió", "fecha": "Fecha", "operativo_asignado": "Operativo asignado",
        "datos_generales": "DATOS GENERALES", "tipo": "TIPO", "origen": "ORIGEN", "destino": "DESTINO",
        "cp_origen": "CÓDIGO POSTAL ORIGEN", "cp_destino": "CÓDIGO POSTAL DESTINO",
        "tipo_embarque": "TIPO DE EMBARQUE", "tipo_unidad": "TIPO DE UNIDAD",
        "directa_transbordo": "¿DIRECTA O A TRANSBORDO?", "hacemos_cruce": "¿HACEMOS EL CRUCE?",
        "hazmat": "HAZMAT", "hit_ratio": "HIT RATIO", "un_material": "CONFIRMA UN# DEL MATERIAL",
        "recoleccion": "FECHA Y HORA RECOLECCIÓN", "entrega": "FECHA Y HORA ENTREGA",
        "si": "Sí", "no": "No",
        "direccion_origen": "Dirección origen:", "direccion_destino": "Dirección destino:",
        "descripcion_material": "Descripción del material:", "direccion_aa": "Dirección del AA (si es importación):",
        "requisitos_comentarios": "Requisitos / comentarios:", "correo_solicitante": "Correo del solicitante:",
        "respuesta": "RESPUESTA DE TRANSPORTE TERRESTRE", "respuestas": "RESPUESTAS DE TRANSPORTE TERRESTRE",
        "sin_respuesta": "Sin respuesta todavía.", "generico": "Transporte Terrestre",
        "sin_cotizacion": "Sin cotización asociada (fue eliminada o la solicitud se creó suelta).",
        "pie": "AV2 Logistics · Documento generado desde Transporte Terrestre Internacional para uso interno / envío al cliente.",
        "regresar": "Regresar", "descargar_pdf": "Descargar PDF", "vista_previa_de": "Vista previa de",
    },
    "en": {
        "lang": "en",
        "slogan": "International Ground Transportation · Request",
        "generado": "Generated", "pidio": "Requested by", "fecha": "Date",
        "operativo_asignado": "Assigned operator",
        "datos_generales": "GENERAL DATA", "tipo": "TYPE", "origen": "ORIGIN", "destino": "DESTINATION",
        "cp_origen": "ORIGIN ZIP CODE", "cp_destino": "DESTINATION ZIP CODE",
        "tipo_embarque": "SHIPMENT TYPE", "tipo_unidad": "UNIT TYPE",
        "directa_transbordo": "DIRECT OR TRANSLOAD?", "hacemos_cruce": "DO WE HANDLE THE CROSSING?",
        "hazmat": "HAZMAT", "hit_ratio": "HIT RATIO", "un_material": "CONFIRM MATERIAL UN#",
        "recoleccion": "PICKUP DATE AND TIME", "entrega": "DELIVERY DATE AND TIME",
        "si": "Yes", "no": "No",
        "direccion_origen": "Origin address:", "direccion_destino": "Destination address:",
        "descripcion_material": "Material description:", "direccion_aa": "Customs broker address (if import):",
        "requisitos_comentarios": "Requirements / comments:", "correo_solicitante": "Requester's email:",
        "respuesta": "GROUND TRANSPORTATION RESPONSE", "respuestas": "GROUND TRANSPORTATION RESPONSES",
        "sin_respuesta": "No response yet.", "generico": "Ground Transportation",
        "sin_cotizacion": "No linked quote (it was deleted, or the request was created standalone).",
        "pie": "AV2 Logistics · Document generated from International Ground Transportation for internal use / sending to the client.",
        "regresar": "Back", "descargar_pdf": "Download PDF", "vista_previa_de": "Preview of",
    },
}


# Solicitud de Terrestre Internacional que Pricing todavía no abre.
SQL_TTI_NUEVA_PARA_PRICING = "(s.estado = 'Por Cotizar')"


@app.route("/transporte-terrestre")
@transporte_terrestre_required
def transporte_terrestre():
    # Filtro de Mes (fecha de creación, hora del centro de México; default:
    # mes en curso) y Solicitada por — mismo tablero que Transporte Nacional.
    hoy = datetime.now(TZ_LOCAL).date()
    mes_actual = hoy.strftime("%Y-%m")
    meses_opciones = [o for o in opciones_mes() if o["value"] <= mes_actual][::-1]
    mes_seleccionado = request.args.get("mes", "").strip()
    if mes_seleccionado not in {o["value"] for o in meses_opciones}:
        mes_seleccionado = mes_actual
    anio_sel, mes_num_sel = (int(x) for x in mes_seleccionado.split("-"))
    fecha_inicio_mes = date(anio_sel, mes_num_sel, 1)
    fecha_fin_mes_excl = date(anio_sel + (mes_num_sel == 12), mes_num_sel % 12 + 1, 1)
    db = get_db()
    filas = db.execute("""
        SELECT
            s.id, s.referencia, s.tipo_embarque, s.fecha_creacion, s.estado, s.creado_por, s.creado_en,
            """ + SQL_TTI_NUEVA_PARA_PRICING + """ AS nueva_para_pricing,
            (SELECT count(*) FROM crm_solicitudes_transporte_terrestre_archivos a WHERE a.solicitud_id = s.id) AS num_archivos,
            co.id AS cotizacion_id, co.id_cotizacion, co.estatus AS cotizacion_estatus,
            co.fecha_vencimiento AS cotizacion_fecha_vencimiento,
            ac.razon_social AS cliente_nombre,
            op.nombre_operativo AS operativo_asignado,
            EXISTS (SELECT 1 FROM crm_cotizacion_bookings cb WHERE cb.cotizacion_id = co.id) AS cotizacion_tiene_booking
        FROM crm_solicitudes_transporte_terrestre s
        LEFT JOIN crm_cotizaciones co ON co.id = s.cotizacion_id
        LEFT JOIN asignacion_de_clientes ac ON ac.folio = co.cliente_folio
        LEFT JOIN catalogo_operativos op ON op.id = s.operativo_asignado_id
        WHERE (s.creado_en AT TIME ZONE 'America/Mexico_City') >= %s
          AND (s.creado_en AT TIME ZONE 'America/Mexico_City') < %s
        ORDER BY (s.estado = 'Por Cotizar') DESC, (s.estado = 'Cotización en curso') DESC,
                 (s.estado = 'Información Faltante') DESC, s.creado_en DESC
    """, (fecha_inicio_mes, fecha_fin_mes_excl)).fetchall()
    db.close()
    filas = agregar_estatus_cotizacion_solicitudes(filas)

    # Estadístico por usuario (del mes elegido, antes de filtrar por
    # solicitante): mismas cifras que las tarjetas, un renglón por usuario.
    estadistico_usuarios = {}
    for f in filas:
        u = estadistico_usuarios.setdefault(f["creado_por"] or "—", {
            "usuario": f["creado_por"] or "—", "total": 0, "por_cotizar": 0, "en_curso": 0, "cotizada": 0,
            "faltante": 0, "rechazada": 0, "vigente": 0, "ganada": 0, "perdida": 0,
        })
        u["total"] += 1
        clave_estado = {"Por Cotizar": "por_cotizar", "Cotización en curso": "en_curso", "Cotizada": "cotizada",
                        "Información Faltante": "faltante", "Rechazada": "rechazada"}.get(f["estado"])
        if clave_estado:
            u[clave_estado] += 1
        if f.get("cotizacion_estatus_actual") in ("vigente", "ganada", "perdida"):
            u[f["cotizacion_estatus_actual"]] += 1
    estadistico_usuarios = sorted(estadistico_usuarios.values(), key=lambda u: (-u["total"], u["usuario"].lower()))

    solicitantes = sorted({f["creado_por"] for f in filas if f["creado_por"]}, key=str.lower)
    solicitante = request.args.get("solicitante", "").strip()
    if solicitante not in solicitantes:
        solicitante = ""
    if solicitante:
        filas = [f for f in filas if f["creado_por"] == solicitante]

    # Tarjetas: (clave del filtro, etiqueta, clase de color, conteo).
    def contar(cond):
        return sum(1 for f in filas if cond(f))
    tarjetas = [
        ("", "Solicitudes", "", len(filas)),
        ("estado:Por Cotizar", "Por Cotizar", "pendiente", contar(lambda f: f["estado"] == "Por Cotizar")),
        ("estado:Cotización en curso", "Cotización en curso", "curso", contar(lambda f: f["estado"] == "Cotización en curso")),
        ("estado:Cotizada", "Cotizada", "cotizada", contar(lambda f: f["estado"] == "Cotizada")),
        ("estado:Información Faltante", "Información Faltante", "faltante", contar(lambda f: f["estado"] == "Información Faltante")),
        ("estado:Rechazada", "Rechazada", "perdida", contar(lambda f: f["estado"] == "Rechazada")),
        ("resultado:vigente", "Vigentes", "vigente", contar(lambda f: f.get("cotizacion_estatus_actual") == "vigente")),
        ("resultado:ganada", "Ganadas", "ganada", contar(lambda f: f.get("cotizacion_estatus_actual") == "ganada")),
        ("resultado:perdida", "Perdidas", "perdida", contar(lambda f: f.get("cotizacion_estatus_actual") == "perdida")),
    ]
    return render_template(
        "transporte_terrestre.html", filas=filas, tarjetas=tarjetas,
        meses_opciones=meses_opciones, mes_seleccionado=mes_seleccionado,
        solicitantes=solicitantes, solicitante=solicitante, estadistico_usuarios=estadistico_usuarios,
    )


@app.route("/transporte-terrestre/<int:solicitud_id>")
@transporte_terrestre_required
def transporte_terrestre_detalle(solicitud_id):
    db = get_db()
    fila = db.execute("""
        SELECT
            s.*,
            co.id AS cotizacion_id, co.id_cotizacion,
            ac.razon_social AS cliente_nombre
        FROM crm_solicitudes_transporte_terrestre s
        LEFT JOIN crm_cotizaciones co ON co.id = s.cotizacion_id
        LEFT JOIN asignacion_de_clientes ac ON ac.folio = co.cliente_folio
        WHERE s.id = %s
    """, (solicitud_id,)).fetchone()
    if fila is None:
        db.close()
        flash("Solicitud no encontrada.")
        return redirect(url_for("transporte_terrestre"))
    operativos = db.execute("""
        SELECT co.id, co.nombre_operativo
        FROM catalogo_operativos co
        LEFT JOIN app_user_permissions p ON p.user_id = co.user_id
        WHERE co.activo = true
          AND (coalesce(p.es_admin, false) OR coalesce(p.puede_transporte_terrestre, false) OR co.id = %s)
        ORDER BY co.nombre_operativo
    """, (fila["operativo_asignado_id"],)).fetchall()
    respuestas = db.execute("""
        SELECT id, respuesta, respondido_por, creado_en
        FROM crm_solicitudes_transporte_terrestre_respuestas
        WHERE solicitud_id = %s
        ORDER BY creado_en DESC
    """, (solicitud_id,)).fetchall()
    archivos = archivos_transporte_nacional(db, solicitud_id, tipo="terrestre")
    # Abrirla desde la bandeja de Pricing apaga el aviso de "nueva".
    db.execute(
        "UPDATE crm_solicitudes_transporte_terrestre SET visto_por_pricing_en = coalesce(visto_por_pricing_en, now()), "
        "estado = CASE WHEN estado = %s THEN %s ELSE estado END WHERE id = %s",
        (TTI_POR_COTIZAR, TTI_EN_CURSO, solicitud_id),
    )
    if fila["estado"] == TTI_POR_COTIZAR:
        fila = {**fila, "estado": TTI_EN_CURSO}
    db.commit()
    db.close()
    return render_template(
        "transporte_terrestre_detalle.html", fila=fila, estados=ESTADOS_FINALES_TRANSPORTE_TERRESTRE,
        operativos=operativos, respuestas=respuestas, archivos=archivos,
    )


@app.route("/transporte-terrestre/<int:solicitud_id>/responder", methods=["POST"])
@transporte_terrestre_required
def transporte_terrestre_responder(solicitud_id):
    estado = request.form.get("estado", "").strip()
    if estado not in ESTADOS_FINALES_TRANSPORTE_TERRESTRE:
        flash("Elige Cotizada, Información Faltante o Rechazada para guardar la respuesta.")
        return redirect(url_for("transporte_terrestre_detalle", solicitud_id=solicitud_id))
    respuesta = (request.form.get("respuesta_transporte_terrestre", "") or "").strip()[:4000] or None
    operativo_raw = (request.form.get("operativo_asignado_id", "") or "").strip()
    operativo_id = int(operativo_raw) if operativo_raw.isdigit() else None
    usuario = session.get("usuario", "")

    db = get_db()
    db.execute("""
        UPDATE crm_solicitudes_transporte_terrestre
        SET estado = %s, respuesta_transporte_terrestre = %s, respondido_por = %s, respondido_en = now(),
            operativo_asignado_id = %s
        WHERE id = %s
    """, (estado, respuesta, usuario, operativo_id, solicitud_id))
    if respuesta:
        db.execute("""
            INSERT INTO crm_solicitudes_transporte_terrestre_respuestas (solicitud_id, respuesta, respondido_por)
            VALUES (%s, %s, %s)
        """, (solicitud_id, respuesta, usuario))
    _, errores_archivos = guardar_archivos_transporte_nacional(
        db, solicitud_id, request.files.getlist("archivos"), origen="pricing", tipo="terrestre",
    )
    db.commit()
    db.close()
    flash("Solicitud actualizada.")
    for error_archivo in errores_archivos:
        flash(f"Archivo no adjuntado — {error_archivo}.")
    return redirect(url_for("transporte_terrestre_detalle", solicitud_id=solicitud_id))


@app.route("/transporte-terrestre/archivo/<int:archivo_id>")
@login_required
def transporte_terrestre_archivo(archivo_id):
    db = get_db()
    archivo = db.execute("""
        SELECT a.nombre_archivo, a.tipo_mime, a.contenido, s.cotizacion_id
        FROM crm_solicitudes_transporte_terrestre_archivos a
        JOIN crm_solicitudes_transporte_terrestre s ON s.id = a.solicitud_id
        WHERE a.id = %s
    """, (archivo_id,)).fetchone()
    if archivo is None or not puede_ver_solicitud_transporte_terrestre(db, archivo):
        db.close()
        flash("Archivo no encontrado.")
        return redirect(url_for(primera_pagina_permitida()))
    db.close()
    extension = archivo["nombre_archivo"].rsplit(".", 1)[-1].lower() if "." in archivo["nombre_archivo"] else ""
    tipos_imagen = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg"}
    if extension in tipos_imagen:
        return send_file(
            io.BytesIO(bytes(archivo["contenido"])), mimetype=tipos_imagen[extension],
            as_attachment=False, download_name=archivo["nombre_archivo"],
        )
    return send_file(
        io.BytesIO(bytes(archivo["contenido"])), mimetype=archivo["tipo_mime"],
        as_attachment=True, download_name=archivo["nombre_archivo"],
    )


def puede_ver_solicitud_transporte_terrestre(db, fila):
    """True si el usuario en sesión puede ver esta solicitud: es del
    departamento de Transporte Terrestre, o tiene acceso al CRM y puede ver
    la cotización de la que salió (mismo criterio de plazas que el resto
    del CRM). Calcado de puede_ver_solicitud_pricing()."""
    if usuario_puede_transporte_terrestre():
        return True
    if not usuario_puede_ver_crm():
        return False
    if not fila["cotizacion_id"]:
        return False
    return cotizacion_visible_para_usuario(db, fila["cotizacion_id"])


def generar_pdf_transporte_terrestre(db, fila, idioma="es"):
    """PDF (bytes) de una solicitud de Transporte Terrestre Internacional —
    lo usan la descarga/vista y el aviso por correo al crearla."""
    operativo = None
    if fila["operativo_asignado_id"]:
        operativo = db.execute(
            "SELECT nombre_operativo FROM catalogo_operativos WHERE id = %s", (fila["operativo_asignado_id"],)
        ).fetchone()
    respuestas = db.execute("""
        SELECT respuesta, respondido_por, creado_en
        FROM crm_solicitudes_transporte_terrestre_respuestas
        WHERE solicitud_id = %s
        ORDER BY creado_en ASC
    """, (fila["id"],)).fetchall()
    html = render_template(
        "transporte_terrestre_pdf.html", fila=fila, operativo=operativo["nombre_operativo"] if operativo else None,
        respuestas=respuestas, generado_en=datetime.now(TZ_LOCAL), idioma=idioma, t=TRANSPORTE_TERRESTRE_TEXTOS[idioma],
    )
    buffer = io.BytesIO()
    resultado = pisa.CreatePDF(src=html, dest=buffer, encoding="utf-8")
    return None if resultado.err else buffer.getvalue()


# Avisos por correo de solicitudes nuevas a Pricing: el primero es el
# destinatario y el resto va en copia.
# Terrestre Internacional → Arnold Cano y Armando Villanueva Silva.
CORREOS_AVISO_TRANSPORTE_TERRESTRE = [
    "arnold.cano@av2logistics.com", "avillanueva@av2logistics.com", "ramon.villanueva@av2logistics.com",
]
# Transporte Nacional → Laura Chávez y Kassandra.
CORREOS_AVISO_TRANSPORTE_NACIONAL = [
    "operaciones13@av2logistics.com", "operaciones16@av2logistics.com", "ramon.villanueva@av2logistics.com",
]


def avisar_nueva_solicitud_transporte_terrestre(solicitud_id):
    """Manda el PDF de una solicitud nueva de Transporte Terrestre
    Internacional a Pricing (un solo correo, el resto en copia). Regresa
    None si salió bien o el texto del error."""
    db = get_db()
    try:
        fila = db.execute("""
            SELECT s.*, co.id AS cotizacion_id, co.id_cotizacion, ac.razon_social AS cliente_nombre
            FROM crm_solicitudes_transporte_terrestre s
            LEFT JOIN crm_cotizaciones co ON co.id = s.cotizacion_id
            LEFT JOIN asignacion_de_clientes ac ON ac.folio = co.cliente_folio
            WHERE s.id = %s
        """, (solicitud_id,)).fetchone()
        if fila is None:
            return "solicitud no encontrada"
        pdf = generar_pdf_transporte_terrestre(db, fila)
    finally:
        db.close()
    if pdf is None:
        return "no se pudo generar el PDF"
    enlace = url_for("transporte_terrestre_detalle", solicitud_id=solicitud_id, _external=True)
    cuerpo = render_template_string("""
        <p>Se recibió una nueva solicitud de <b>Transporte Terrestre Internacional</b>.</p>
        <table style="border-collapse:collapse;font-size:14px;">
          <tr><td style="padding:2px 12px 2px 0;color:#666;">Referencia</td><td><b>{{ f.referencia }}</b></td></tr>
          <tr><td style="padding:2px 12px 2px 0;color:#666;">Cotización</td><td>{{ f.id_cotizacion or '—' }}{% if f.cliente_nombre %} · {{ f.cliente_nombre }}{% endif %}</td></tr>
          <tr><td style="padding:2px 12px 2px 0;color:#666;">Solicitó</td><td>{{ f.creado_por or '—' }}</td></tr>
          <tr><td style="padding:2px 12px 2px 0;color:#666;">Tipo</td><td>{{ f.tipo_embarque or '—' }}{% if f.tipo_unidad %} · {{ f.tipo_unidad }}{% endif %}</td></tr>
          <tr><td style="padding:2px 12px 2px 0;color:#666;">Origen → Destino</td><td>{{ f.codigo_postal_origen or '—' }} → {{ f.codigo_postal_destino or '—' }}</td></tr>
        </table>
        <p>Adjunto el PDF de la solicitud. Para contestarla: <a href="{{ enlace }}">{{ enlace }}</a></p>
    """, f=fila, enlace=enlace)
    try:
        enviar_correo_smtp(
            CORREOS_AVISO_TRANSPORTE_TERRESTRE[0],
            f"Nueva solicitud Transporte Terrestre Internacional {fila['referencia']}",
            cuerpo, adjuntos=[(f"{fila['referencia']}.pdf", pdf)], cc=CORREOS_AVISO_TRANSPORTE_TERRESTRE[1:],
        )
    except Exception as exc:
        app.logger.exception("No se pudo enviar el aviso de la solicitud %s", fila["referencia"])
        return str(exc)
    return None


@app.route("/transporte-terrestre/<int:solicitud_id>/pdf")
@login_required
def transporte_terrestre_pdf(solicitud_id):
    db = get_db()
    fila = db.execute("""
        SELECT
            s.*,
            co.id AS cotizacion_id, co.id_cotizacion,
            ac.razon_social AS cliente_nombre
        FROM crm_solicitudes_transporte_terrestre s
        LEFT JOIN crm_cotizaciones co ON co.id = s.cotizacion_id
        LEFT JOIN asignacion_de_clientes ac ON ac.folio = co.cliente_folio
        WHERE s.id = %s
    """, (solicitud_id,)).fetchone()
    if fila is None or not puede_ver_solicitud_transporte_terrestre(db, fila):
        db.close()
        flash("Solicitud no encontrada.")
        return redirect(url_for(primera_pagina_permitida()))
    idioma = request.args.get("idioma", "es")
    if idioma not in PRICING_IDIOMAS:
        idioma = "es"
    pdf = generar_pdf_transporte_terrestre(db, fila, idioma)
    db.close()
    if pdf is None:
        flash("No se pudo generar el PDF de la solicitud.")
        return redirect(url_for("transporte_terrestre_detalle", solicitud_id=solicitud_id))
    buffer = io.BytesIO(pdf)
    return send_file(
        buffer, as_attachment=request.args.get("descargar") == "1",
        download_name=f"{fila['referencia']}.pdf", mimetype="application/pdf",
    )


@app.route("/transporte-terrestre/<int:solicitud_id>/ver")
@login_required
def transporte_terrestre_ver(solicitud_id):
    """Pantalla intermedia para revisar el PDF de una solicitud (visor +
    botón de descarga explícito) antes de que el vendedor decida guardarlo.
    Marca la solicitud como vista, lo que le quita el aviso de "Nuevo" que
    ve el vendedor en la cotización cuando Transporte Terrestre responde."""
    db = get_db()
    fila = db.execute(
        "SELECT id, referencia, cotizacion_id FROM crm_solicitudes_transporte_terrestre WHERE id = %s",
        (solicitud_id,),
    ).fetchone()
    if fila is None or not puede_ver_solicitud_transporte_terrestre(db, fila):
        db.close()
        flash("Solicitud no encontrada.")
        return redirect(url_for(primera_pagina_permitida()))
    db.execute(
        "UPDATE crm_solicitudes_transporte_terrestre SET visto_por_vendedor_en = now() WHERE id = %s",
        (solicitud_id,),
    )
    db.commit()
    db.close()
    idioma = request.args.get("idioma", "es")
    if idioma not in PRICING_IDIOMAS:
        idioma = "es"
    return render_template("transporte_terrestre_pdf_ver.html", fila=fila, idioma=idioma, t=TRANSPORTE_TERRESTRE_TEXTOS[idioma])


ESTADOS_SOLICITUD_TRANSPORTE_NACIONAL = ["Solicitud", "En proceso", "Cotizado", "Información Pendiente", "Rechazada"]
ESTADOS_FINALES_TRANSPORTE_NACIONAL = ["Cotizado", "Información Pendiente", "Rechazada"]

# "Nueva para Pricing": pendiente de contestar y el operativo no la ha
# abierto desde que se creó o desde que el vendedor la regresó con
# comentarios (alias de tabla "s").
SQL_TN_NUEVA_PARA_PRICING = """(
    s.estado IN ('Solicitud', 'En proceso')
    AND (s.visto_por_pricing_en IS NULL OR s.visto_por_pricing_en < coalesce(s.reenviado_en, s.creado_en))
)"""


@app.route("/transporte-nacional")
@transporte_nacional_required
def transporte_nacional():
    # Filtro de Mes (por fecha de creación, hora del centro de México);
    # default: mes en curso.
    hoy = datetime.now(TZ_LOCAL).date()
    mes_actual = hoy.strftime("%Y-%m")
    meses_opciones = [o for o in opciones_mes() if o["value"] <= mes_actual][::-1]
    mes_seleccionado = request.args.get("mes", "").strip()
    if mes_seleccionado not in {o["value"] for o in meses_opciones}:
        mes_seleccionado = mes_actual
    anio_sel, mes_num_sel = (int(x) for x in mes_seleccionado.split("-"))
    fecha_inicio_mes = date(anio_sel, mes_num_sel, 1)
    fecha_fin_mes_excl = date(anio_sel + (mes_num_sel == 12), mes_num_sel % 12 + 1, 1)
    # Buscador (q): busca en TODOS los meses y estatus por TN, cotización,
    # cliente, quien solicitó o fecha (2026-10-20, 20/10/2026, 20-10). Sin
    # búsqueda se usa el filtro de Mes.
    busqueda = (request.args.get("q", "") or "").strip()[:100]
    if busqueda:
        # Búsqueda no exacta: cada palabra puede estar en cualquier campo y en
        # cualquier orden ("inside 20/10", "laura ftl"), sin importar
        # mayúsculas ni acentos.
        sin_acentos = "translate(lower({}), 'áéíóúüñ', 'aeiouun')"
        texto_fila = sin_acentos.format("""concat_ws(' ',
            s.referencia, s.creado_por, co.id_cotizacion, ac.razon_social, op.nombre_operativo,
            (SELECT concat_ws(' ', p.vendedor_asociado, p.desarrollador_asociado) FROM auth.users uu
               JOIN app_user_permissions p ON p.user_id = uu.id WHERE lower(uu.email) = lower(s.creado_por)),
            s.proveedor, s.observaciones, s.tipo_servicio, s.estado, s.cp_origen, s.cp_destino,
            to_char(s.creado_en AT TIME ZONE 'America/Mexico_City', 'YYYY-MM-DD DD/MM/YYYY DD-MM-YYYY'))""")
        palabras = [w for w in busqueda.split() if w][:8]
        filtro_sql = "(" + " AND ".join(f"{texto_fila} LIKE {sin_acentos.format('%s')}" for _ in palabras) + ")"
        filtro_params = tuple(f"%{w}%" for w in palabras)
    else:
        filtro_sql = """(s.creado_en AT TIME ZONE 'America/Mexico_City') >= %s
          AND (s.creado_en AT TIME ZONE 'America/Mexico_City') < %s"""
        filtro_params = (fecha_inicio_mes, fecha_fin_mes_excl)
    db = get_db()
    filas = db.execute("""
        SELECT
            s.id, s.referencia, s.tipo_servicio, s.creado_en, s.estado, s.creado_por,
            s.proveedor, s.observaciones, s.reenviado_en,
            (SELECT count(*) FROM crm_solicitudes_transporte_nacional_archivos a WHERE a.solicitud_id = s.id) AS num_archivos,
            """ + SQL_TN_NUEVA_PARA_PRICING + """ AS nueva_para_pricing,
            co.id AS cotizacion_id, co.id_cotizacion, co.estatus AS cotizacion_estatus,
            co.fecha_vencimiento AS cotizacion_fecha_vencimiento,
            ac.razon_social AS cliente_nombre,
            op.nombre_operativo AS operativo_asignado,
            EXISTS (SELECT 1 FROM crm_cotizacion_bookings cb WHERE cb.cotizacion_id = co.id) AS cotizacion_tiene_booking
        FROM crm_solicitudes_transporte_nacional s
        LEFT JOIN crm_cotizaciones co ON co.id = s.cotizacion_id
        LEFT JOIN asignacion_de_clientes ac ON ac.folio = co.cliente_folio
        LEFT JOIN catalogo_operativos op ON op.id = s.operativo_asignado_id
        WHERE """ + filtro_sql + """
        ORDER BY (s.estado = 'Solicitud') DESC, (s.estado = 'En proceso') DESC, s.creado_en DESC
    """, filtro_params).fetchall()
    db.close()
    filas = agregar_estatus_cotizacion_solicitudes(filas)

    # Grupo de cada fila (para tarjetas y estadístico).
    def grupo_tn(f):
        if f["estado"] in ("Solicitud", "En proceso"):
            return "por_cotizar"
        return {"Cotizado": "cotizada", "Rechazada": "rechazada", "Información Pendiente": "pendiente_info"}.get(f["estado"], "otro")

    # Estadístico por usuario (del mes elegido, antes de filtrar por
    # solicitante): mismas cifras que las tarjetas.
    estadistico_usuarios = {}
    for f in filas:
        u = estadistico_usuarios.setdefault(f["creado_por"] or "—", {
            "usuario": f["creado_por"] or "—", "total": 0, "por_cotizar": 0, "cotizada": 0, "pendiente_info": 0,
            "rechazada": 0, "ftl": 0, "ltl": 0, "vigente": 0, "ganada": 0, "perdida": 0,
        })
        u["total"] += 1
        g = grupo_tn(f)
        if g in u:
            u[g] += 1
        if f["tipo_servicio"] in ("FTL", "LTL"):
            u[f["tipo_servicio"].lower()] += 1
        if f.get("cotizacion_estatus_actual") in ("vigente", "ganada", "perdida"):
            u[f["cotizacion_estatus_actual"]] += 1
    estadistico_usuarios = sorted(estadistico_usuarios.values(), key=lambda u: (-u["total"], u["usuario"].lower()))

    solicitantes = sorted({f["creado_por"] for f in filas if f["creado_por"]}, key=str.lower)
    solicitante = request.args.get("solicitante", "").strip()
    if solicitante not in solicitantes:
        solicitante = ""
    if solicitante:
        filas = [f for f in filas if f["creado_por"] == solicitante]

    for f in filas:
        f["grupo"] = grupo_tn(f)

    def contar(cond):
        return sum(1 for f in filas if cond(f))
    # Tarjetas: (clave del filtro, etiqueta, clase de color, conteo).
    tarjetas = [
        ("", "Solicitudes", "", len(filas)),
        ("grupo:por_cotizar", "Por cotizar", "pendiente", contar(lambda f: f["grupo"] == "por_cotizar")),
        ("grupo:cotizada", "Cotizadas", "cotizada", contar(lambda f: f["grupo"] == "cotizada")),
        ("grupo:pendiente_info", "Información Pendiente", "faltante", contar(lambda f: f["grupo"] == "pendiente_info")),
        ("grupo:rechazada", "Rechazadas", "perdida", contar(lambda f: f["grupo"] == "rechazada")),
        ("tipo:FTL", "FTL", "", contar(lambda f: f["tipo_servicio"] == "FTL")),
        ("tipo:LTL", "LTL", "", contar(lambda f: f["tipo_servicio"] == "LTL")),
        ("resultado:vigente", "Vigentes", "vigente", contar(lambda f: f.get("cotizacion_estatus_actual") == "vigente")),
        ("resultado:ganada", "Ganadas", "ganada", contar(lambda f: f.get("cotizacion_estatus_actual") == "ganada")),
        ("resultado:perdida", "Perdidas", "perdida", contar(lambda f: f.get("cotizacion_estatus_actual") == "perdida")),
    ]
    return render_template(
        "transporte_nacional.html", filas=filas, tarjetas=tarjetas,
        meses_opciones=meses_opciones, mes_seleccionado=mes_seleccionado,
        solicitantes=solicitantes, solicitante=solicitante, estadistico_usuarios=estadistico_usuarios,
        # Las cotizadas se ocultan de la tabla salvo que se marque "Mostrar
        # cotizadas" (siguen contando en las tarjetas). Si el vendedor la
        # regresa con comentarios, vuelve a "Solicitud" y reaparece sola.
        mostrar_cotizadas=bool(busqueda) or request.args.get("mostrar_cotizadas") == "1",
        busqueda=busqueda,
    )


@app.route("/transporte-nacional/<int:solicitud_id>")
@transporte_nacional_required
def transporte_nacional_detalle(solicitud_id):
    db = get_db()
    fila = db.execute("""
        SELECT
            s.*,
            co.id AS cotizacion_id, co.id_cotizacion,
            ac.razon_social AS cliente_nombre
        FROM crm_solicitudes_transporte_nacional s
        LEFT JOIN crm_cotizaciones co ON co.id = s.cotizacion_id
        LEFT JOIN asignacion_de_clientes ac ON ac.folio = co.cliente_folio
        WHERE s.id = %s
    """, (solicitud_id,)).fetchone()
    if fila is None:
        db.close()
        flash("Solicitud no encontrada.")
        return redirect(url_for("transporte_nacional"))
    operativos = db.execute("""
        SELECT co.id, co.nombre_operativo
        FROM catalogo_operativos co
        LEFT JOIN app_user_permissions p ON p.user_id = co.user_id
        WHERE co.activo = true
          AND (coalesce(p.es_admin, false) OR coalesce(p.puede_transporte_nacional, false) OR co.id = %s)
        ORDER BY co.nombre_operativo
    """, (fila["operativo_asignado_id"],)).fetchall()
    respuestas = db.execute("""
        SELECT id, respuesta, respondido_por, creado_en
        FROM crm_solicitudes_transporte_nacional_respuestas
        WHERE solicitud_id = %s
        ORDER BY creado_en DESC
    """, (solicitud_id,)).fetchall()
    comentarios = db.execute("""
        SELECT comentario, creado_por, creado_en
        FROM crm_solicitudes_transporte_nacional_comentarios
        WHERE solicitud_id = %s
        ORDER BY creado_en DESC
    """, (solicitud_id,)).fetchall()
    archivos = archivos_transporte_nacional(db, solicitud_id)
    # Abrirla desde la bandeja de Pricing apaga el aviso de "nueva/editada".
    db.execute(
        "UPDATE crm_solicitudes_transporte_nacional SET visto_por_pricing_en = now() WHERE id = %s", (solicitud_id,)
    )
    db.commit()
    db.close()
    return render_template(
        "transporte_nacional_detalle.html", fila=fila, estados=ESTADOS_FINALES_TRANSPORTE_NACIONAL,
        operativos=operativos, respuestas=respuestas, comentarios=comentarios, archivos=archivos,
    )


@app.route("/transporte-nacional/archivo/<int:archivo_id>")
@login_required
def transporte_nacional_archivo(archivo_id):
    db = get_db()
    archivo = db.execute("""
        SELECT a.nombre_archivo, a.tipo_mime, a.contenido, s.cotizacion_id
        FROM crm_solicitudes_transporte_nacional_archivos a
        JOIN crm_solicitudes_transporte_nacional s ON s.id = a.solicitud_id
        WHERE a.id = %s
    """, (archivo_id,)).fetchone()
    if archivo is None or not puede_ver_solicitud_transporte_nacional(db, archivo):
        db.close()
        flash("Archivo no encontrado.")
        return redirect(url_for(primera_pagina_permitida()))
    db.close()
    # Las imágenes se muestran en el navegador (miniaturas / imágenes
    # pegadas en la respuesta); el tipo se fija por extensión, nunca por lo
    # que mandó el navegador al subirla. Todo lo demás se descarga.
    extension = archivo["nombre_archivo"].rsplit(".", 1)[-1].lower() if "." in archivo["nombre_archivo"] else ""
    tipos_imagen = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg"}
    if extension in tipos_imagen:
        return send_file(
            io.BytesIO(bytes(archivo["contenido"])), mimetype=tipos_imagen[extension],
            as_attachment=False, download_name=archivo["nombre_archivo"],
        )
    return send_file(
        io.BytesIO(bytes(archivo["contenido"])), mimetype=archivo["tipo_mime"],
        as_attachment=True, download_name=archivo["nombre_archivo"],
    )


@app.route("/transporte-nacional/<int:solicitud_id>/responder", methods=["POST"])
@transporte_nacional_required
def transporte_nacional_responder(solicitud_id):
    estado = request.form.get("estado", "").strip()
    if estado not in ESTADOS_FINALES_TRANSPORTE_NACIONAL:
        flash("Elige Cotizado, Información Pendiente o Rechazada para guardar la respuesta.")
        return redirect(url_for("transporte_nacional_detalle", solicitud_id=solicitud_id))
    respuesta = (request.form.get("respuesta_transporte_nacional", "") or "").strip()[:4000] or None
    operativo_raw = (request.form.get("operativo_asignado_id", "") or "").strip()
    operativo_id = int(operativo_raw) if operativo_raw.isdigit() else None
    proveedor = (request.form.get("proveedor", "") or "").strip()[:200] or None
    observaciones = (request.form.get("observaciones", "") or "").strip()[:4000] or None
    usuario = session.get("usuario", "")

    db = get_db()
    db.execute("""
        UPDATE crm_solicitudes_transporte_nacional
        SET estado = %s, respuesta_transporte_nacional = %s, respondido_por = %s, respondido_en = now(),
            operativo_asignado_id = %s, proveedor = %s, observaciones = %s
        WHERE id = %s
    """, (estado, respuesta, usuario, operativo_id, proveedor, observaciones, solicitud_id))
    if respuesta:
        db.execute("""
            INSERT INTO crm_solicitudes_transporte_nacional_respuestas (solicitud_id, respuesta, respondido_por)
            VALUES (%s, %s, %s)
        """, (solicitud_id, respuesta, usuario))
    _, errores_archivos = guardar_archivos_transporte_nacional(db, solicitud_id, request.files.getlist("archivos"), origen="pricing")
    db.commit()
    db.close()
    flash("Solicitud actualizada.")
    for error in errores_archivos:
        flash(f"Archivo no adjuntado — {error}.")
    return redirect(url_for("transporte_nacional_detalle", solicitud_id=solicitud_id))


@app.route("/transporte-nacional/<int:solicitud_id>/reenviar", methods=["GET", "POST"])
@login_required
def transporte_nacional_reenviar(solicitud_id):
    """El vendedor regresa una solicitud a Pricing con comentarios nuevos:
    vuelve a "Solicitud" y le aparece otra vez como nueva (editada) al
    operativo, en la bandeja y en la campana de notificaciones."""
    db = get_db()
    fila = db.execute("""
        SELECT s.*, co.id_cotizacion
        FROM crm_solicitudes_transporte_nacional s
        LEFT JOIN crm_cotizaciones co ON co.id = s.cotizacion_id
        WHERE s.id = %s
    """, (solicitud_id,)).fetchone()
    if fila is None or not puede_ver_solicitud_transporte_nacional(db, fila):
        db.close()
        flash("Solicitud no encontrada.")
        return redirect(url_for(primera_pagina_permitida()))

    if request.method == "POST":
        comentario = (request.form.get("comentario", "") or "").strip()[:4000]
        if not comentario:
            db.close()
            flash("Escribe los comentarios para Pricing.")
            return redirect(url_for("transporte_nacional_reenviar", solicitud_id=solicitud_id))
        db.execute("""
            INSERT INTO crm_solicitudes_transporte_nacional_comentarios (solicitud_id, comentario, creado_por)
            VALUES (%s, %s, %s)
        """, (solicitud_id, comentario, session.get("usuario", "")))
        db.execute(
            "UPDATE crm_solicitudes_transporte_nacional SET estado = 'Solicitud', reenviado_en = now() WHERE id = %s",
            (solicitud_id,),
        )
        _, errores_archivos = guardar_archivos_transporte_nacional(db, solicitud_id, request.files.getlist("archivos"))
        db.commit()
        db.close()
        flash(f"Solicitud {fila['referencia']} regresada a Transporte Nacional con tus comentarios.")
        error_aviso = avisar_nueva_solicitud_transporte_nacional(solicitud_id, comentario=comentario)
        if error_aviso:
            flash(f"Se guardaron tus comentarios, pero no se pudo enviar el correo a Pricing ({error_aviso}).")
        for error in errores_archivos:
            flash(f"Archivo no adjuntado — {error}.")
        if fila["cotizacion_id"]:
            return redirect(url_for("crm_cotizacion_detalle", cotizacion_id=fila["cotizacion_id"]))
        return redirect(url_for(primera_pagina_permitida()))

    respuestas = db.execute("""
        SELECT respuesta, respondido_por, creado_en
        FROM crm_solicitudes_transporte_nacional_respuestas
        WHERE solicitud_id = %s
        ORDER BY creado_en DESC
    """, (solicitud_id,)).fetchall()
    comentarios = db.execute("""
        SELECT comentario, creado_por, creado_en
        FROM crm_solicitudes_transporte_nacional_comentarios
        WHERE solicitud_id = %s
        ORDER BY creado_en DESC
    """, (solicitud_id,)).fetchall()
    archivos = archivos_transporte_nacional(db, solicitud_id)
    db.close()
    nav_groups = agrupar_nav_crm("cotizaciones")
    return render_template(
        "transporte_nacional_reenviar.html", nav_groups=nav_groups,
        titulo_pagina=f"Editar solicitud {fila['referencia']}",
        fila=fila, respuestas=respuestas, comentarios=comentarios, archivos=archivos,
    )


def puede_ver_solicitud_transporte_nacional(db, fila):
    """True si el usuario en sesión puede ver esta solicitud: es del
    departamento de Transporte Nacional, o tiene acceso al CRM y puede ver
    la cotización de la que salió. Calcado de puede_ver_solicitud_transporte_terrestre()."""
    if usuario_puede_transporte_nacional():
        return True
    if not usuario_puede_ver_crm():
        return False
    if not fila["cotizacion_id"]:
        return False
    return cotizacion_visible_para_usuario(db, fila["cotizacion_id"])


def generar_pdf_transporte_nacional(db, fila):
    """PDF (bytes) de una solicitud de Transporte Nacional — lo usan la
    descarga/vista y el aviso por correo al crearla."""
    operativo = None
    if fila["operativo_asignado_id"]:
        operativo = db.execute(
            "SELECT nombre_operativo FROM catalogo_operativos WHERE id = %s", (fila["operativo_asignado_id"],)
        ).fetchone()
    respuestas = db.execute("""
        SELECT respuesta, respondido_por, creado_en
        FROM crm_solicitudes_transporte_nacional_respuestas
        WHERE solicitud_id = %s
        ORDER BY creado_en ASC
    """, (fila["id"],)).fetchall()
    html = render_template(
        "transporte_nacional_pdf.html", fila=fila, operativo=operativo["nombre_operativo"] if operativo else None,
        respuestas=respuestas, generado_en=datetime.now(TZ_LOCAL),
    )
    buffer = io.BytesIO()
    resultado = pisa.CreatePDF(src=html, dest=buffer, encoding="utf-8")
    return None if resultado.err else buffer.getvalue()


def avisar_nueva_solicitud_transporte_nacional(solicitud_id, comentario=None):
    """Manda el PDF de una solicitud de Transporte Nacional a Pricing
    (CORREOS_AVISO_TRANSPORTE_NACIONAL). Con `comentario` es el aviso de
    "Retroalimentación de cotización" (el vendedor la regresó con
    comentarios); sin él, el de solicitud nueva. Regresa None o el error."""
    db = get_db()
    try:
        fila = db.execute("""
            SELECT s.*, co.id AS cotizacion_id, co.id_cotizacion, ac.razon_social AS cliente_nombre
            FROM crm_solicitudes_transporte_nacional s
            LEFT JOIN crm_cotizaciones co ON co.id = s.cotizacion_id
            LEFT JOIN asignacion_de_clientes ac ON ac.folio = co.cliente_folio
            WHERE s.id = %s
        """, (solicitud_id,)).fetchone()
        if fila is None:
            return "solicitud no encontrada"
        pdf = generar_pdf_transporte_nacional(db, fila)
    finally:
        db.close()
    if pdf is None:
        return "no se pudo generar el PDF"
    enlace = url_for("transporte_nacional_detalle", solicitud_id=solicitud_id, _external=True)
    cuerpo = render_template_string("""
        {% if comentario %}
        <p><b>Retroalimentación de cotización</b> — el área comercial regresó la solicitud de <b>Transporte Nacional</b> con estos comentarios:</p>
        <div style="background:#fff7ed;border:1px solid #fdba74;border-radius:8px;padding:10px 14px;margin:0 0 12px;white-space:pre-line;font-size:14px;">{{ comentario }}</div>
        {% else %}
        <p>Se recibió una nueva solicitud de <b>Transporte Nacional</b>.</p>
        {% endif %}
        <table style="border-collapse:collapse;font-size:14px;">
          <tr><td style="padding:2px 12px 2px 0;color:#666;">Referencia</td><td><b>{{ f.referencia }}</b></td></tr>
          <tr><td style="padding:2px 12px 2px 0;color:#666;">Cotización</td><td>{{ f.id_cotizacion or '—' }}{% if f.cliente_nombre %} · {{ f.cliente_nombre }}{% endif %}</td></tr>
          <tr><td style="padding:2px 12px 2px 0;color:#666;">Solicitó</td><td>{{ f.creado_por or '—' }}</td></tr>
          <tr><td style="padding:2px 12px 2px 0;color:#666;">Servicio</td><td>{{ f.tipo_servicio or '—' }}{% if f.unidad_dedicada %} · {{ f.unidad_dedicada }}{% endif %}</td></tr>
          <tr><td style="padding:2px 12px 2px 0;color:#666;">CP Origen → Destino</td><td>{{ f.cp_origen or '—' }} → {{ f.cp_destino or '—' }}</td></tr>
        </table>
        <p>Adjunto el PDF de la solicitud. Para contestarla: <a href="{{ enlace }}">{{ enlace }}</a></p>
    """, f=fila, enlace=enlace, comentario=comentario)
    try:
        enviar_correo_smtp(
            CORREOS_AVISO_TRANSPORTE_NACIONAL[0],
            (f"Retroalimentación de cotización · Transporte Nacional {fila['referencia']}" if comentario
             else f"Nueva solicitud Transporte Nacional {fila['referencia']}"),
            cuerpo, adjuntos=[(f"{fila['referencia']}.pdf", pdf)], cc=CORREOS_AVISO_TRANSPORTE_NACIONAL[1:],
        )
    except Exception as exc:
        app.logger.exception("No se pudo enviar el aviso de la solicitud %s", fila["referencia"])
        return str(exc)
    return None


@app.route("/transporte-nacional/<int:solicitud_id>/pdf")
@login_required
def transporte_nacional_pdf(solicitud_id):
    db = get_db()
    fila = db.execute("""
        SELECT
            s.*,
            co.id AS cotizacion_id, co.id_cotizacion,
            ac.razon_social AS cliente_nombre
        FROM crm_solicitudes_transporte_nacional s
        LEFT JOIN crm_cotizaciones co ON co.id = s.cotizacion_id
        LEFT JOIN asignacion_de_clientes ac ON ac.folio = co.cliente_folio
        WHERE s.id = %s
    """, (solicitud_id,)).fetchone()
    if fila is None or not puede_ver_solicitud_transporte_nacional(db, fila):
        db.close()
        flash("Solicitud no encontrada.")
        return redirect(url_for(primera_pagina_permitida()))
    pdf = generar_pdf_transporte_nacional(db, fila)
    db.close()
    if pdf is None:
        flash("No se pudo generar el PDF de la solicitud.")
        return redirect(url_for("transporte_nacional_detalle", solicitud_id=solicitud_id))
    buffer = io.BytesIO(pdf)
    return send_file(
        buffer, as_attachment=request.args.get("descargar") == "1",
        download_name=f"{fila['referencia']}.pdf", mimetype="application/pdf",
    )


@app.route("/transporte-terrestre/<int:solicitud_id>/visto", methods=["POST"])
@login_required
def transporte_terrestre_marcar_visto(solicitud_id):
    """Igual que transporte_nacional_marcar_visto: la ventana de archivos de
    la cotización quita el aviso de "Nuevo" al abrirse."""
    db = get_db()
    fila = db.execute(
        "SELECT id, referencia, cotizacion_id FROM crm_solicitudes_transporte_terrestre WHERE id = %s",
        (solicitud_id,),
    ).fetchone()
    if fila is None or not puede_ver_solicitud_transporte_terrestre(db, fila):
        db.close()
        return jsonify({"ok": False}), 404
    db.execute(
        "UPDATE crm_solicitudes_transporte_terrestre SET visto_por_vendedor_en = now() WHERE id = %s",
        (solicitud_id,),
    )
    db.commit()
    db.close()
    return jsonify({"ok": True})


@app.route("/transporte-nacional/<int:solicitud_id>/visto", methods=["POST"])
@login_required
def transporte_nacional_marcar_visto(solicitud_id):
    """Lo llama la ventana de archivos de la cotización al abrirse: quita el
    aviso de "Nuevo" igual que abrir el PDF (transporte_nacional_ver)."""
    db = get_db()
    fila = db.execute(
        "SELECT id, referencia, cotizacion_id FROM crm_solicitudes_transporte_nacional WHERE id = %s",
        (solicitud_id,),
    ).fetchone()
    if fila is None or not puede_ver_solicitud_transporte_nacional(db, fila):
        db.close()
        return jsonify({"ok": False}), 404
    db.execute(
        "UPDATE crm_solicitudes_transporte_nacional SET visto_por_vendedor_en = now() WHERE id = %s",
        (solicitud_id,),
    )
    db.commit()
    db.close()
    return jsonify({"ok": True})


@app.route("/transporte-nacional/<int:solicitud_id>/ver")
@login_required
def transporte_nacional_ver(solicitud_id):
    """Pantalla intermedia para revisar el PDF de una solicitud (visor +
    botón de descarga explícito) antes de que el vendedor decida guardarlo.
    Marca la solicitud como vista, lo que le quita el aviso de "Nuevo" que
    ve el vendedor en la cotización cuando Transporte Nacional responde."""
    db = get_db()
    fila = db.execute(
        "SELECT id, referencia, cotizacion_id FROM crm_solicitudes_transporte_nacional WHERE id = %s",
        (solicitud_id,),
    ).fetchone()
    if fila is None or not puede_ver_solicitud_transporte_nacional(db, fila):
        db.close()
        flash("Solicitud no encontrada.")
        return redirect(url_for(primera_pagina_permitida()))
    db.execute(
        "UPDATE crm_solicitudes_transporte_nacional SET visto_por_vendedor_en = now() WHERE id = %s",
        (solicitud_id,),
    )
    db.commit()
    db.close()
    return render_template("transporte_nacional_pdf_ver.html", fila=fila)


@app.route("/crm/cotizaciones/<int:cotizacion_id>/aplicar-booking", methods=["POST"])
@crm_required
def crm_cotizacion_aplicar_booking(cotizacion_id):
    """Liga uno o varios bookings reales a la cotización: la marca como
    Ganada (basta con tener ≥1 booking aplicado). Se puede seguir
    aplicando más bookings después, pero no si ya está Perdida."""
    referencias = [r.strip() for r in request.form.getlist("booking_referencia") if r.strip()]
    if not referencias:
        flash("Selecciona al menos un booking antes de aplicar.")
        return redirect(url_for("crm_cotizacion_detalle", cotizacion_id=cotizacion_id))

    db = get_db()
    cotizacion = db.execute("SELECT estatus, cliente_folio FROM crm_cotizaciones WHERE id = %s", (cotizacion_id,)).fetchone()
    if cotizacion is None:
        db.close()
        flash("Cotización no encontrada.")
        return redirect(url_for("crm_seccion", slug="cotizaciones"))
    if not usuario_puede_ver_cotizacion(db, cotizacion["cliente_folio"], cotizacion_id):
        db.close()
        flash("Cotización no encontrada.")
        return redirect(url_for("crm_seccion", slug="cotizaciones"))
    if cotizacion["estatus"] == "perdida":
        db.close()
        flash("Esta cotización está marcada como Perdida; no se le pueden aplicar bookings.")
        return redirect(url_for("crm_cotizacion_detalle", cotizacion_id=cotizacion_id))

    aplicados, ya_tomados, no_existen = [], [], []
    for referencia in referencias:
        booking = db.execute("SELECT referencia FROM reporte_bookings WHERE referencia = %s", (referencia,)).fetchone()
        if booking is None:
            no_existen.append(referencia)
            continue
        try:
            db.execute(
                "INSERT INTO crm_cotizacion_bookings (cotizacion_id, booking_referencia) VALUES (%s, %s)",
                (cotizacion_id, referencia),
            )
            db.commit()
            aplicados.append(referencia)
        except psycopg.errors.UniqueViolation:
            db.rollback()
            ya_tomados.append(referencia)
    db.close()

    mensajes = []
    if aplicados:
        mensajes.append(f"Aplicados {len(aplicados)} booking(s): {', '.join(aplicados)}.")
    if ya_tomados:
        mensajes.append(f"Ya estaban aplicados a otra cotización: {', '.join(ya_tomados)}.")
    if no_existen:
        mensajes.append(f"No existen: {', '.join(no_existen)}.")
    flash(" ".join(mensajes) if mensajes else "No se aplicó ningún booking.")
    return redirect(url_for("crm_cotizacion_detalle", cotizacion_id=cotizacion_id))


@app.route("/crm/cotizaciones/<int:cotizacion_id>/marcar-perdida", methods=["POST"])
@crm_required
def crm_cotizacion_marcar_perdida(cotizacion_id):
    """Marca la cotización como Perdida; exige un motivo del catálogo
    (Catálogos → Motivos de Pérdida). No aplica si ya tiene bookings
    ganados — una cotización ganada no se puede volver a perder."""
    motivo_id_raw = request.form.get("motivo_perdida_id", "").strip()
    motivo_id = int(motivo_id_raw) if motivo_id_raw.isdigit() else None
    comentario = request.form.get("comentario_perdida", "").strip()[:2000]
    if motivo_id is None:
        flash("Selecciona un motivo antes de marcar la cotización como Perdida.")
        return redirect(url_for("crm_cotizacion_detalle", cotizacion_id=cotizacion_id))

    db = get_db()
    cotizacion = db.execute("SELECT id, cliente_folio FROM crm_cotizaciones WHERE id = %s", (cotizacion_id,)).fetchone()
    if cotizacion is None:
        db.close()
        flash("Cotización no encontrada.")
        return redirect(url_for("crm_seccion", slug="cotizaciones"))
    if not usuario_puede_ver_cotizacion(db, cotizacion["cliente_folio"], cotizacion_id):
        db.close()
        flash("Cotización no encontrada.")
        return redirect(url_for("crm_seccion", slug="cotizaciones"))
    tiene_bookings = db.execute(
        "SELECT 1 FROM crm_cotizacion_bookings WHERE cotizacion_id = %s LIMIT 1", (cotizacion_id,)
    ).fetchone() is not None
    if tiene_bookings:
        db.close()
        flash("Esta cotización ya está Ganada; no se puede marcar como Perdida.")
        return redirect(url_for("crm_cotizacion_detalle", cotizacion_id=cotizacion_id))
    motivo = db.execute("SELECT id FROM crm_motivos_perdida WHERE id = %s", (motivo_id,)).fetchone()
    if motivo is None:
        db.close()
        flash("Ese motivo no existe.")
        return redirect(url_for("crm_cotizacion_detalle", cotizacion_id=cotizacion_id))

    db.execute(
        "UPDATE crm_cotizaciones SET estatus = 'perdida', motivo_perdida_id = %s, comentario_perdida = %s, perdida_en = now() WHERE id = %s",
        (motivo_id, comentario or None, cotizacion_id),
    )
    db.commit()
    db.close()
    flash("Cotización marcada como Perdida.")
    return redirect(url_for("crm_cotizacion_detalle", cotizacion_id=cotizacion_id))


@app.route("/crm/cotizaciones/<int:cotizacion_id>/clonar", methods=["POST"])
@crm_required
def crm_cotizacion_clonar(cotizacion_id):
    nuevo_id = clonar_cotizacion_crm(cotizacion_id)
    if nuevo_id is None:
        flash("Cotización no encontrada.")
        return redirect(url_for("crm_seccion", slug="cotizaciones"))
    flash("Cotización clonada correctamente.")
    return redirect(url_for("crm_cotizacion_editar", cotizacion_id=nuevo_id))


@app.route("/crm/cotizaciones/<int:cotizacion_id>/vista")
@crm_required
def crm_cotizacion_vista(cotizacion_id):
    documento = construir_documento_cotizacion_crm(cotizacion_id)
    if documento is None:
        flash("Cotización no encontrada.")
        return redirect(url_for("crm_seccion", slug="cotizaciones"))
    idioma = request.args.get("idioma", "es")
    if idioma not in COTIZACION_IDIOMAS:
        idioma = "es"
    incluir_pricing = request.args.get("incluir_pricing") == "1"
    return render_template(
        "crm_cotizacion_vista.html", doc=documento, cotizacion_id=cotizacion_id,
        idioma=idioma, t=COTIZACION_TEXTOS[idioma], incluir_pricing=incluir_pricing,
    )


def nombre_archivo_cotizacion(documento, idioma="es"):
    """Nombre del PDF descargado: el ID de la cotización seguido de su
    nombre (p. ej. "COT-00533381 MS MOTORS - IMPORTACION SHANGHAI-MANZANILLO.pdf").
    Se quitan los caracteres que Windows/macOS no permiten en un nombre de
    archivo (la "/" se cambia por " - "). En inglés se agrega " (EN)"."""
    nombre = (documento.get("nombre_cotizacion") or "").strip()
    nombre = nombre.replace("/", " - ").replace("\\", " - ")
    nombre = re.sub(r'[<>:"|?*\x00-\x1f]', "", nombre)
    nombre = re.sub(r"\s+", " ", nombre).strip(" .-")
    base = " ".join(x for x in (documento.get("id_cotizacion") or "Cotizacion", nombre) if x)[:150].rstrip(" .-")
    return f"{base}{' (EN)' if idioma == 'en' else ''}.pdf"


@app.route("/crm/cotizaciones/<int:cotizacion_id>/pdf")
@crm_required
def crm_cotizacion_pdf(cotizacion_id):
    documento = construir_documento_cotizacion_crm(cotizacion_id)
    if documento is None:
        flash("Cotización no encontrada.")
        return redirect(url_for("crm_seccion", slug="cotizaciones"))
    idioma = request.args.get("idioma", "es")
    if idioma not in COTIZACION_IDIOMAS:
        idioma = "es"
    incluir_pricing = request.args.get("incluir_pricing") == "1"

    html = render_template(
        "crm_cotizacion_pdf.html", doc=documento, idioma=idioma, t=COTIZACION_TEXTOS[idioma],
        incluir_pricing=incluir_pricing,
    )
    buffer = io.BytesIO()
    resultado = pisa.CreatePDF(src=html, dest=buffer, encoding="utf-8")
    if resultado.err:
        flash("No se pudo generar el PDF de la cotización.")
        return redirect(url_for("crm_cotizacion_vista", cotizacion_id=cotizacion_id, idioma=idioma, incluir_pricing="1" if incluir_pricing else "0"))
    buffer.seek(0)
    return send_file(
        buffer, as_attachment=True, download_name=nombre_archivo_cotizacion(documento, idioma),
        mimetype="application/pdf",
    )


@app.route("/crm/productos", methods=["GET", "POST"])
@crm_required
@crm_catalogo_admin_required
def crm_productos():
    """Catálogo Productos = Tipo Ingreso/Egreso (crm_tipos_ingreso_egreso):
    un solo catálogo, visible aquí y usado como Producto en Cotizaciones."""
    db = get_db()
    if request.method == "POST":
        nombre = request.form.get("nombre", "").strip()
        if not nombre:
            flash("El nombre es obligatorio.")
        else:
            db.execute("INSERT INTO crm_tipos_ingreso_egreso (nombre) VALUES (%s)", (nombre,))
            db.commit()
        db.close()
        return redirect(url_for("crm_productos"))

    filas = db.execute("""
        SELECT id, nombre, concepto_ingles, naturaleza, producto, porcentaje_iva, porcentaje_ret, bloqueado
        FROM crm_tipos_ingreso_egreso WHERE producto IS NOT NULL AND producto <> '' ORDER BY nombre
    """).fetchall()
    db.close()
    productos = [{
        "id": f["id"],
        "nombre": f["nombre"],
        "concepto_ingles": f["concepto_ingles"] or "",
        "naturaleza": f["naturaleza"] or "",
        "producto": f["producto"] or "",
        "porcentaje_iva": float(f["porcentaje_iva"]) if f["porcentaje_iva"] is not None else 0,
        "porcentaje_ret": float(f["porcentaje_ret"]) if f["porcentaje_ret"] is not None else 0,
        "bloqueado": f["bloqueado"],
    } for f in filas]
    nav_groups = agrupar_nav_crm("productos")
    return render_template("crm_productos.html", nav_groups=nav_groups, titulo_pagina="Productos", productos=productos)


@app.route("/crm/productos/<int:producto_id>/eliminar", methods=["POST"])
@crm_required
@crm_catalogo_admin_required
def crm_producto_eliminar(producto_id):
    db = get_db()
    db.execute("DELETE FROM crm_tipos_ingreso_egreso WHERE id = %s", (producto_id,))
    db.commit()
    db.close()
    return redirect(url_for("crm_productos"))


@app.route("/crm/motivos-perdida", methods=["GET", "POST"])
@crm_required
@crm_catalogo_admin_required
def crm_motivos_perdida():
    """Catálogo de motivos por los que se puede perder una cotización;
    obligatorio para poder marcarla como Perdida (CRM → Cotizaciones)."""
    db = get_db()
    if request.method == "POST":
        nombre = request.form.get("nombre", "").strip().upper()
        if not nombre:
            flash("El nombre es obligatorio.")
        else:
            db.execute(
                "INSERT INTO crm_motivos_perdida (nombre) VALUES (%s) ON CONFLICT (nombre) DO NOTHING", (nombre,)
            )
            db.commit()
        db.close()
        return redirect(url_for("crm_motivos_perdida"))

    filas = db.execute("SELECT id, nombre FROM crm_motivos_perdida ORDER BY nombre").fetchall()
    db.close()
    nav_groups = agrupar_nav_crm("motivos-perdida")
    return render_template("crm_motivos_perdida.html", nav_groups=nav_groups, titulo_pagina="Motivos de Pérdida", motivos=filas)


@app.route("/crm/motivos-perdida/<int:motivo_id>/eliminar", methods=["POST"])
@crm_required
@crm_catalogo_admin_required
def crm_motivo_perdida_eliminar(motivo_id):
    db = get_db()
    db.execute("DELETE FROM crm_motivos_perdida WHERE id = %s", (motivo_id,))
    db.commit()
    db.close()
    return redirect(url_for("crm_motivos_perdida"))


@app.route("/crm/actividades", methods=["GET", "POST"])
@crm_required
@crm_catalogo_admin_required
def crm_actividades():
    """Catálogo de tipos de actividad que puede registrar un vendedor
    (visitas, llamadas, juntas virtuales, etc.), cada una con su meta
    mensual esperada. Es la base de la futura bitácora de Tareas y de
    las categorías "Activities" del Scorecard de CRM → Resultados."""
    db = get_db()
    if request.method == "POST":
        nombre = request.form.get("nombre", "").strip().upper()
        meta_mensual = request.form.get("meta_mensual", type=int)
        if not nombre or meta_mensual is None or meta_mensual < 0:
            flash("Captura un nombre y una meta mensual válida (0 o más).")
        else:
            db.execute(
                "INSERT INTO crm_actividades (nombre, meta_mensual) VALUES (%s, %s) "
                "ON CONFLICT (nombre) DO NOTHING",
                (nombre, meta_mensual),
            )
            db.commit()
        db.close()
        return redirect(url_for("crm_actividades"))

    filas = db.execute("SELECT id, nombre, meta_mensual FROM crm_actividades ORDER BY nombre").fetchall()
    db.close()
    nav_groups = agrupar_nav_crm("actividades")
    return render_template("crm_actividades.html", nav_groups=nav_groups, titulo_pagina="Actividades", actividades=filas)


@app.route("/crm/actividades/<int:actividad_id>/editar", methods=["POST"])
@crm_required
@crm_catalogo_admin_required
def crm_actividad_editar(actividad_id):
    db = get_db()
    meta_mensual = request.form.get("meta_mensual", type=int)
    if meta_mensual is None or meta_mensual < 0:
        flash("La meta mensual debe ser un número válido (0 o más).")
    else:
        db.execute("UPDATE crm_actividades SET meta_mensual = %s WHERE id = %s", (meta_mensual, actividad_id))
        db.commit()
    db.close()
    return redirect(url_for("crm_actividades"))


@app.route("/crm/actividades/<int:actividad_id>/eliminar", methods=["POST"])
@crm_required
@crm_catalogo_admin_required
def crm_actividad_eliminar(actividad_id):
    db = get_db()
    db.execute("DELETE FROM crm_actividades WHERE id = %s", (actividad_id,))
    db.commit()
    db.close()
    return redirect(url_for("crm_actividades"))


ACTIVIDADES_CON_BITACORA = {"VIRTUAL MEETING", "CUSTOMER FACING VISIT"}
ACTIVIDAD_LLAMADA = "CALLS"


def _leer_formulario_tarea(db):
    """Parsea y valida el formulario de Nueva/Editar tarea (mismos campos
    en los dos casos). Regresa (datos, error): si error es None, `datos`
    trae ya las llaves listas para el INSERT/UPDATE de crm_tareas."""
    actividad_id = request.form.get("actividad_id", type=int)
    vendedor = request.form.get("vendedor", "").strip()
    fecha = fecha_valida_o_vacia(request.form.get("fecha", ""))
    tipo_contacto = request.form.get("tipo_contacto", "").strip()
    cliente_folio = request.form.get("cliente_folio", type=int)
    prospecto_nombre = request.form.get("prospecto_nombre", "").strip()[:100]
    nombres_asistentes = request.form.getlist("asistente_nombre[]")
    companias_asistentes = request.form.getlist("asistente_compania[]")
    asistentes = [
        {"nombre": n.strip(), "compania": c.strip()}
        for n, c in zip(nombres_asistentes, companias_asistentes)
        if n.strip() or c.strip()
    ]
    asunto = request.form.get("asunto", "").strip()
    acuerdos = request.form.get("acuerdos", "").strip()
    responsables = request.form.get("responsables", "").strip()
    fecha_compromiso = fecha_valida_o_vacia(request.form.get("fecha_compromiso", ""))

    llamada_persona = request.form.get("llamada_persona", "").strip()
    llamada_telefono = request.form.get("llamada_telefono", "").strip()[:50]
    llamada_asunto = request.form.get("llamada_asunto", "").strip()
    fecha_proxima_llamada = fecha_valida_o_vacia(request.form.get("fecha_proxima_llamada", ""))

    error = None
    actividad = db.execute("SELECT id, nombre FROM crm_actividades WHERE id = %s", (actividad_id,)).fetchone() if actividad_id else None
    nombre_actividad = (actividad["nombre"] or "").strip().upper() if actividad else ""
    es_bitacora = nombre_actividad in ACTIVIDADES_CON_BITACORA
    es_llamada = nombre_actividad == ACTIVIDAD_LLAMADA
    if not actividad:
        error = "Elige una actividad válida."
    elif not vendedor:
        error = "Elige un vendedor."
    elif not fecha:
        error = "Captura una fecha válida."
    elif es_llamada and not llamada_persona:
        error = "Captura la persona a la que se llamó."
    elif es_llamada and not llamada_asunto:
        error = "Captura el asunto / observaciones de la llamada."
    elif vendedor_forzado_usuario() and normalizar(vendedor) != normalizar(vendedor_forzado_usuario()):
        error = "Solo puedes registrar tareas a tu propio nombre."
    elif not (es_bitacora or es_llamada):
        pass
    elif tipo_contacto not in ("cliente", "prospecto"):
        error = "Indica si es Cliente o Prospecto."
    elif tipo_contacto == "cliente" and not cliente_folio:
        error = "Elige un cliente del catálogo."
    elif tipo_contacto == "prospecto" and not prospecto_nombre:
        error = "Captura el nombre del prospecto (máx. 100 caracteres)."
    elif es_bitacora and not asunto:
        error = "Captura el asunto."
    elif vendedor_forzado_usuario() and normalizar(vendedor) != normalizar(vendedor_forzado_usuario()):
        error = "Solo puedes registrar tareas a tu propio nombre."

    if es_bitacora:
        datos = {
            "actividad_id": actividad_id, "vendedor": vendedor, "fecha": fecha, "tipo_contacto": tipo_contacto,
            "cliente_folio": cliente_folio if tipo_contacto == "cliente" else None,
            "prospecto_nombre": prospecto_nombre if tipo_contacto == "prospecto" else None,
            "asistentes": json.dumps(asistentes), "asunto": asunto, "acuerdos": acuerdos or None,
            "responsables": responsables or None, "fecha_compromiso": fecha_compromiso or None,
            "llamada_persona": None, "llamada_telefono": None, "fecha_proxima_llamada": None,
        }
    else:
        datos = {
            "actividad_id": actividad_id, "vendedor": vendedor, "fecha": fecha,
            "tipo_contacto": tipo_contacto if es_llamada else None,
            "cliente_folio": cliente_folio if es_llamada and tipo_contacto == "cliente" else None,
            "prospecto_nombre": prospecto_nombre if es_llamada and tipo_contacto == "prospecto" else None,
            "asistentes": "[]",
            "asunto": (llamada_asunto or None) if es_llamada else None, "acuerdos": None,
            "responsables": None, "fecha_compromiso": None,
            "llamada_persona": llamada_persona or None if es_llamada else None,
            "llamada_telefono": llamada_telefono or None if es_llamada else None,
            "fecha_proxima_llamada": fecha_proxima_llamada or None if es_llamada else None,
        }
    return datos, error


@app.route("/crm/tareas", methods=["GET", "POST"])
@crm_required
def crm_tareas():
    """Bitácora de tareas (Virtual Meeting / Customer Facing Visit, por
    ahora): quien registra elige Actividad y Vendedor, y para esas dos
    actividades captura Cliente/Prospecto + Asistentes/Compañía + Asunto +
    Acuerdos + Responsables + Fecha de compromiso. Una tarea recién creada
    no cuenta para nada todavía: hace falta que alguien con el permiso
    Autorizador de Minutas la lea (crm_tarea_vista) y la autorice
    (crm_tarea_autorizar) para que sume en las categorías "Activities" del
    Scorecard de CRM → Resultados (ver SCORECARD_CATEGORIAS y el conteo de
    tareas_autorizadas en construir_inicio_crm)."""
    db = get_db()
    plazas_permitidas = plazas_permitidas_usuario()
    nav_groups = agrupar_nav_crm("tareas")

    if request.method == "POST":
        datos, error = _leer_formulario_tarea(db)
        if error:
            flash(error)
        else:
            # Evita duplicados por doble clic / reenvío: serializa los
            # guardados del mismo vendedor y no inserta si ya existe una
            # tarea idéntica en todos sus campos.
            db.execute("SELECT pg_advisory_xact_lock(hashtext('crm_tarea_nueva'), hashtext(%s))", (normalizar(datos["vendedor"]),))
            duplicada = db.execute("""
                SELECT 1 FROM crm_tareas
                WHERE vendedor = %(vendedor)s AND actividad_id = %(actividad_id)s AND fecha = %(fecha)s
                  AND tipo_contacto IS NOT DISTINCT FROM %(tipo_contacto)s
                  AND cliente_folio IS NOT DISTINCT FROM %(cliente_folio)s
                  AND prospecto_nombre IS NOT DISTINCT FROM %(prospecto_nombre)s
                  AND asistentes = %(asistentes)s AND asunto IS NOT DISTINCT FROM %(asunto)s
                  AND acuerdos IS NOT DISTINCT FROM %(acuerdos)s
                  AND responsables IS NOT DISTINCT FROM %(responsables)s
                  AND fecha_compromiso IS NOT DISTINCT FROM %(fecha_compromiso)s::date
                  AND llamada_persona IS NOT DISTINCT FROM %(llamada_persona)s
                  AND llamada_telefono IS NOT DISTINCT FROM %(llamada_telefono)s
                  AND fecha_proxima_llamada IS NOT DISTINCT FROM %(fecha_proxima_llamada)s::date
                LIMIT 1
            """, datos).fetchone()
            if duplicada:
                db.rollback()
                flash("Esta tarea ya estaba registrada; no se guardó de nuevo.")
            else:
                creador_id = session.get("usuario_id") or None
                sin_autorizacion = bool(creador_id and db.execute(
                    "SELECT 1 FROM app_user_permissions WHERE user_id = %s AND tareas_sin_autorizacion", (creador_id,)
                ).fetchone())
                db.execute("""
                INSERT INTO crm_tareas (
                    actividad_id, vendedor, fecha, tipo_contacto, cliente_folio, prospecto_nombre,
                    asistentes, asunto, acuerdos, responsables, fecha_compromiso, creado_por_user_id,
                    autorizada, autorizado_por_user_id, autorizado_en,
                    llamada_persona, llamada_telefono, fecha_proxima_llamada
                ) VALUES (
                    %(actividad_id)s, %(vendedor)s, %(fecha)s, %(tipo_contacto)s, %(cliente_folio)s, %(prospecto_nombre)s,
                    %(asistentes)s, %(asunto)s, %(acuerdos)s, %(responsables)s, %(fecha_compromiso)s, %(creado_por_user_id)s,
                    %(autorizada)s, %(autorizado_por_user_id)s, CASE WHEN %(autorizada)s THEN now() END,
                    %(llamada_persona)s, %(llamada_telefono)s, %(fecha_proxima_llamada)s::date
                )
            """, {**datos, "creado_por_user_id": creador_id, "autorizada": sin_autorizacion,
                  "autorizado_por_user_id": creador_id if sin_autorizacion else None})
                db.commit()
                # Confirmación visible y que la tarea recién guardada se vea:
                # se regresa al mes de la tarea y, si quedó autorizada sola
                # (Tareas sin autorización), con "Mostrar autorizadas".
                flash("Tarea guardada" + (" y autorizada automáticamente." if sin_autorizacion else "; queda pendiente de autorizar."))
                mes_redirect = datos["fecha"][:7] if datos.get("fecha") else request.form.get("mes", "")
                db.close()
                return redirect(url_for(
                    "crm_tareas", mes=mes_redirect,
                    mostrar_autorizadas="1" if sin_autorizacion else request.form.get("mostrar_autorizadas", ""),
                    plaza=request.form.get("plaza", ""),
                    actividad=request.form.getlist("actividad_filtro"),
                    vendedor=request.form.get("vendedor_filtro", ""),
                    creador=request.form.get("creador_filtro", ""),
                ))
        db.close()
        return redirect(url_for(
            "crm_tareas", mes=request.form.get("mes", ""),
            mostrar_autorizadas=request.form.get("mostrar_autorizadas", ""),
        plaza=request.form.get("plaza", ""),
        actividad=request.form.getlist("actividad_filtro"),
        vendedor=request.form.get("vendedor_filtro", ""),
        creador=request.form.get("creador_filtro", ""),
        ))

    hoy = datetime.now(TZ_LOCAL).date()
    mes_param = request.args.get("mes", "").strip()
    mes_seleccionado = mes_param if mes_param in MESES_VALIDOS else hoy.strftime("%Y-%m")
    mostrar_autorizadas = request.args.get("mostrar_autorizadas") == "1"
    anio_sel, mes_num_sel = (int(x) for x in mes_seleccionado.split("-"))
    fecha_inicio_mes = date(anio_sel, mes_num_sel, 1)
    fecha_fin_mes = date(anio_sel, mes_num_sel, calendar.monthrange(anio_sel, mes_num_sel)[1])
    # Mes anterior para comparar las tarjetas: si el mes elegido es el mes en
    # curso, solo los mismos días (1 a hoy); si no, el mes completo.
    fecha_fin_mes_ant = fecha_inicio_mes - timedelta(days=1)
    fecha_inicio_mes_ant = fecha_fin_mes_ant.replace(day=1)
    if fecha_inicio_mes <= hoy <= fecha_fin_mes:
        fecha_fin_mes_ant = fecha_inicio_mes_ant.replace(day=min(hoy.day, fecha_fin_mes_ant.day))

    vendedor_forzado = vendedor_forzado_usuario()
    plaza_por_vendedor = {
        normalizar(r["vendedor"]): r["plaza"] for r in db.execute("SELECT vendedor, plaza FROM catalogo_vendedores")
    }
    if vendedor_forzado:
        vendedores_opciones = [vendedor_forzado]
    else:
        vendedores_opciones = sorted({
            r["vendedor"] for r in db.execute("SELECT vendedor, plaza FROM catalogo_vendedores")
            if plazas_permitidas is None or r["plaza"] in plazas_permitidas
        })

    actividades = db.execute("SELECT id, nombre, meta_mensual FROM crm_actividades ORDER BY nombre").fetchall()

    # El nombre del vendedor no siempre está escrito igual en el catálogo y en
    # la asignación de clientes ("Melisa Coronado" vs "MELISA CORONADO"): se
    # agrupa por nombre normalizado y se publica con el nombre de cada opción.
    clientes_por_norma = {}
    for r in db.execute("SELECT folio, razon_social, vendedor FROM asignacion_de_clientes WHERE vendedor IS NOT NULL ORDER BY razon_social"):
        clientes_por_norma.setdefault(normalizar(r["vendedor"]), []).append({"folio": r["folio"], "nombre": r["razon_social"]})
    clientes_por_vendedor = {v: clientes_por_norma.get(normalizar(v), []) for v in vendedores_opciones}

    filas = db.execute("""
        SELECT t.id, t.actividad_id, t.fecha, t.vendedor, t.tipo_contacto, t.cliente_folio,
               t.prospecto_nombre, t.asistentes,
               t.asunto, t.acuerdos, t.responsables, t.fecha_compromiso, t.autorizada, t.autorizado_en,
               t.llamada_persona, t.llamada_telefono, t.fecha_proxima_llamada,
               a.nombre AS actividad, ac.razon_social AS cliente_nombre,
               af.nombre_firma AS autorizador_firma, au.email AS autorizador_correo,
               cf.nombre_firma AS creador_firma, cu.email AS creador_correo,
               coalesce(nullif(trim(cp.desarrollador_asociado), ''), nullif(trim(cp.vendedor_asociado), '')) AS creador_asociado
        FROM crm_tareas t
        JOIN crm_actividades a ON a.id = t.actividad_id
        LEFT JOIN asignacion_de_clientes ac ON ac.folio = t.cliente_folio
        LEFT JOIN crm_firmas af ON af.user_id = t.autorizado_por_user_id
        LEFT JOIN auth.users au ON au.id = t.autorizado_por_user_id
        LEFT JOIN crm_firmas cf ON cf.user_id = t.creado_por_user_id
        LEFT JOIN auth.users cu ON cu.id = t.creado_por_user_id
        LEFT JOIN app_user_permissions cp ON cp.user_id = t.creado_por_user_id
        WHERE t.fecha >= %s AND t.fecha <= %s
        ORDER BY t.fecha DESC, t.id DESC
    """, (fecha_inicio_mes_ant.isoformat(), fecha_fin_mes.isoformat())).fetchall()
    db.close()

    tareas_todas = [
        {
            **f, "asistentes": json.loads(f["asistentes"] or "[]"),
            "autorizador_nombre": (f["autorizador_firma"] or nombre_desde_correo(f["autorizador_correo"])) if f["autorizada"] else None,
            "creador_nombre": f["creador_firma"] or f["creador_asociado"] or (nombre_desde_correo(f["creador_correo"]) if f["creador_correo"] else None),
        }
        for f in filas
        if (plazas_permitidas is None or plaza_por_vendedor.get(normalizar(f["vendedor"])) in plazas_permitidas)
        and (not vendedor_forzado or normalizar(f["vendedor"]) == normalizar(vendedor_forzado))
    ]
    tareas_ant = [t for t in tareas_todas if t["fecha"] < fecha_inicio_mes and t["fecha"] <= fecha_fin_mes_ant]
    tareas_todas = [t for t in tareas_todas if t["fecha"] >= fecha_inicio_mes]
    # Filtro por plaza (la plaza es la del vendedor en catalogo_vendedores).
    plazas_opciones = sorted({
        p for p in plaza_por_vendedor.values()
        if p and (plazas_permitidas is None or p in plazas_permitidas)
    })
    plaza_seleccionada = request.args.get("plaza", "").strip()
    if plaza_seleccionada not in plazas_opciones:
        plaza_seleccionada = ""
    if plaza_seleccionada:
        tareas_todas = [t for t in tareas_todas if plaza_por_vendedor.get(normalizar(t["vendedor"])) == plaza_seleccionada]
        tareas_ant = [t for t in tareas_ant if plaza_por_vendedor.get(normalizar(t["vendedor"])) == plaza_seleccionada]
    # Filtro por vendedor: los del catálogo (dentro de la plaza elegida)
    # más cualquiera con tareas este mes aunque no esté en el catálogo.
    vendedores_filtro = {
        normalizar(v): v for v in vendedores_opciones
        if not plaza_seleccionada or plaza_por_vendedor.get(normalizar(v)) == plaza_seleccionada
    }
    for t in tareas_todas:
        vendedores_filtro.setdefault(normalizar(t["vendedor"]), t["vendedor"])
    vendedores_filtro = sorted(vendedores_filtro.values(), key=normalizar)
    vendedor_seleccionado = request.args.get("vendedor", "").strip()
    if normalizar(vendedor_seleccionado) not in {normalizar(v) for v in vendedores_filtro}:
        vendedor_seleccionado = ""
    if vendedor_seleccionado:
        tareas_todas = [t for t in tareas_todas if normalizar(t["vendedor"]) == normalizar(vendedor_seleccionado)]
        tareas_ant = [t for t in tareas_ant if normalizar(t["vendedor"]) == normalizar(vendedor_seleccionado)]
    # Filtro por quién creó la tarea (es a quien se le contabiliza en el
    # Scorecard de CRM → Resultados).
    # Las opciones salen de las tareas ya filtradas por Plaza/Vendedor: sin
    # esos filtros son todos los creadores del mes (se puede elegir solo);
    # con ellos, solo los que crearon tareas de esa plaza/vendedor.
    creadores_filtro = sorted({t["creador_nombre"] for t in tareas_todas if t["creador_nombre"]}, key=normalizar)
    creador_seleccionado = request.args.get("creador", "").strip()
    creador_match = next((c for c in creadores_filtro if normalizar(c) == normalizar(creador_seleccionado)), "")
    if creador_seleccionado and not creador_match:
        creadores_filtro = sorted(creadores_filtro + [creador_seleccionado], key=normalizar)
        creador_match = creador_seleccionado
    creador_seleccionado = creador_match
    if creador_seleccionado:
        tareas_todas = [t for t in tareas_todas if normalizar(t["creador_nombre"] or "") == normalizar(creador_seleccionado)]
        tareas_ant = [t for t in tareas_ant if normalizar(t["creador_nombre"] or "") == normalizar(creador_seleccionado)]
    # Filtro por tipo de actividad (checkboxes + Aplicar). Sin ninguna
    # marcada = todas.
    ids_actividad_validos = {a["id"] for a in actividades}
    actividades_seleccionadas = [
        int(x) for x in request.args.getlist("actividad") if x.isdigit() and int(x) in ids_actividad_validos
    ]
    if actividades_seleccionadas:
        tareas_todas = [t for t in tareas_todas if t["actividad_id"] in actividades_seleccionadas]
        tareas_ant = [t for t in tareas_ant if t["actividad_id"] in actividades_seleccionadas]
    # Tarjetas (mismo criterio que Inicio): por aprobar = CFV + VM sin
    # autorizar; CFV / VM / Calls = autorizadas.
    def contar_tareas(lista):
        nombres = [normalizar(t["actividad"]) for t in lista]
        cfv, vm, calls = normalizar("CUSTOMER FACING VISIT"), normalizar("VIRTUAL MEETING"), normalizar("CALLS")
        return {
            "por_aprobar": sum(1 for t, n in zip(lista, nombres) if not t["autorizada"] and n in (cfv, vm)),
            "customer_facing_visit": sum(1 for t, n in zip(lista, nombres) if t["autorizada"] and n == cfv),
            "virtual_meeting": sum(1 for t, n in zip(lista, nombres) if t["autorizada"] and n == vm),
            # Las llamadas no pasan por autorización: cuentan al registrarse.
            "calls": sum(1 for n in nombres if n == calls),
        }
    tarjetas_actual, tarjetas_ant = contar_tareas(tareas_todas), contar_tareas(tareas_ant)
    tarjetas_tareas = [
        {"clave": k, "etiqueta": etq, "valor": tarjetas_actual[k], "anterior": tarjetas_ant[k],
         "delta": None if k == "por_aprobar" or not tarjetas_ant[k] else (tarjetas_actual[k] - tarjetas_ant[k]) / tarjetas_ant[k] * 100}
        for k, etq in (("por_aprobar", "Tareas por aprobar"), ("customer_facing_visit", "Customer Facing Visit"),
                       ("virtual_meeting", "Virtual Meeting"), ("calls", "Calls"))
    ]
    autorizadas_ocultas = sum(1 for t in tareas_todas if t["autorizada"])
    tareas = tareas_todas if mostrar_autorizadas else [t for t in tareas_todas if not t["autorizada"]]
    # Clic en una tarjeta: la tabla muestra exactamente lo que cuenta esa
    # tarjeta (sin importar "Mostrar autorizadas").
    tarjeta_sel = request.args.get("tarjeta", "").strip()
    _cfv, _vm, _calls = normalizar("CUSTOMER FACING VISIT"), normalizar("VIRTUAL MEETING"), normalizar("CALLS")
    filtros_tarjeta = {
        "por_aprobar": lambda t: not t["autorizada"] and normalizar(t["actividad"]) in (_cfv, _vm),
        "customer_facing_visit": lambda t: t["autorizada"] and normalizar(t["actividad"]) == _cfv,
        "virtual_meeting": lambda t: t["autorizada"] and normalizar(t["actividad"]) == _vm,
        "calls": lambda t: normalizar(t["actividad"]) == _calls,
    }
    if tarjeta_sel in filtros_tarjeta:
        tareas = [t for t in tareas_todas if filtros_tarjeta[tarjeta_sel](t)]
    else:
        tarjeta_sel = ""

    tareas_editar = {
        t["id"]: {
            "actividad_id": t["actividad_id"], "vendedor": t["vendedor"], "fecha": t["fecha"].isoformat(),
            "tipo_contacto": t["tipo_contacto"], "cliente_folio": t["cliente_folio"],
            "prospecto_nombre": t["prospecto_nombre"], "asistentes": t["asistentes"],
            "asunto": t["asunto"], "acuerdos": t["acuerdos"], "responsables": t["responsables"],
            "fecha_compromiso": t["fecha_compromiso"].isoformat() if t["fecha_compromiso"] else "",
            "llamada_persona": t["llamada_persona"] or "", "llamada_telefono": t["llamada_telefono"] or "",
            "fecha_proxima_llamada": t["fecha_proxima_llamada"].isoformat() if t["fecha_proxima_llamada"] else "",
        }
        for t in tareas
    }

    return render_template(
        "crm_tareas.html", nav_groups=nav_groups, titulo_pagina="Tareas",
        mes_seleccionado=mes_seleccionado, opciones_mes=opciones_mes(), hoy_iso=hoy.isoformat(),
        actividades=actividades, vendedores_opciones=vendedores_opciones,
        clientes_por_vendedor_json=json_para_js(clientes_por_vendedor),
        actividades_con_bitacora=sorted(ACTIVIDADES_CON_BITACORA),
        puede_autorizar_minutas=usuario_puede_autorizar_minutas(),
        tareas_editar_json=json_para_js(tareas_editar),
        mostrar_autorizadas=mostrar_autorizadas, autorizadas_ocultas=autorizadas_ocultas,
        tareas=tareas, plazas_opciones=plazas_opciones, plaza_seleccionada=plaza_seleccionada,
        vendedores_filtro=vendedores_filtro, vendedor_seleccionado=vendedor_seleccionado,
        creadores_filtro=creadores_filtro, creador_seleccionado=creador_seleccionado,
        tarjetas_tareas=tarjetas_tareas,
        tarjeta_sel=tarjeta_sel,
        actividades_seleccionadas=actividades_seleccionadas,
    )


def permisos_seguimientos(usuario_id):
    """(ver_todos, ver_plaza) para CRM → Seguimientos."""
    db = get_db()
    fila = db.execute(
        "SELECT ver_seguimientos_todos, ver_seguimientos_plaza FROM app_user_permissions WHERE user_id = %s", (usuario_id,)
    ).fetchone()
    db.close()
    return (bool(fila and fila["ver_seguimientos_todos"]), bool(fila and fila["ver_seguimientos_plaza"]))


# ---------------------------------------------------------------------------
# Reactivación de clientes: clientes que llevan más de un mes sin solicitar un
# booking (y antes sí embarcaban), con un informe para enviarles que muestra sus
# rutas habituales y la disponibilidad de la semana. Fuente: Seguimiento de
# Importaciones (rutas) + Operaciones marítimas (datos de CargoLink) +
# reporte_bookings (para descartar a quien sigue activo en otros servicios).
# ---------------------------------------------------------------------------
# Desde 20 días sin carga el cliente pasa a "Por reactivar"; con menos es recurrente.
DIAS_SIN_BOOKING_REACTIVACION = 20
# Rangos de días sin carga para filtrar "Por reactivar" (clave, etiqueta, desde, hasta inclusive).
RANGOS_DIAS_SIN_CARGA = [
    ("20-30", "20 a 30 días", 20, 30),
    ("31-60", "31 a 60 días", 31, 60),
    ("61-90", "61 a 90 días", 61, 90),
    ("91-120", "91 a 120 días", 91, 120),
    ("121-150", "121 a 150 días", 121, 150),
    ("151-180", "151 a 180 días", 151, 180),
    ("181+", "181 en adelante", 181, None),
]
DISENOS_INFORME_REACTIVACION = [
    (1, "Ruta en portada"), (2, "Tablero ejecutivo"), (3, "Boletos de embarque"),
    (4, "Carta de tu ejecutivo"), (5, "Infografía"),
]
CODIGOS_PUERTO = {
    "XIAMEN": "XMN", "LAZARO CARDENAS": "LZC", "WUHAN": "WUH", "QINGDAO": "TAO", "NINGBO": "NGB", "SHANGHAI": "SHA",
    "MANZANILLO": "ZLO", "VERACRUZ": "VER", "ALTAMIRA": "ATM", "TIANJIN": "TSN", "BUSAN": "PUS", "SHENZHEN": "SZX",
    "YANTIAN": "YTN", "HAMBURGO": "HAM", "HAMBURG": "HAM", "VALENCIA": "VLC", "BARCELONA": "BCN", "ROTTERDAM": "RTM",
    "GUANGZHOU": "CAN", "NANSHA": "NSA", "KAOHSIUNG": "KHH", "HONG KONG": "HKG", "PORT SAID": "PSD", "ISTANBUL": "IST",
    "ESTAMBUL": "IST", "PROGRESO": "PGO", "ENSENADA": "ESE", "BREMERHAVEN": "BRV", "ANTWERP": "ANR", "AMBERES": "ANR",
    "CHENNAI": "MAA", "NHAVA SHEVA": "NSA", "MUNDRA": "MUN", "BEIRUT": "BEY", "PUERTO CALDERA": "CAL", "LISBOA": "LIS",
    "GENOVA": "GOA", "LONG BEACH": "LGB", "LOS ANGELES": "LAX", "HOUSTON": "HOU", "SANTOS": "SSZ", "CALLAO": "CLL",
}
_CORRECCIONES_PUERTO = {"WHUHAN": "WUHAN", "QINDAO": "QINGDAO", "QUINGDAO": "QINGDAO", "NINGPO": "NINGBO"}
_MESES_CORTOS = ["ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic"]


def _puerto_limpio(p):
    """"WUHAN, CHINA", "QINDAO -", "Lazaro Cardenas - Mexico" -> nombre del puerto."""
    t = (p or "").split(" - ")[0].split(",")[0]
    t = re.sub(r"[\s\-]+$", "", t).strip()
    t = _CORRECCIONES_PUERTO.get(t.upper(), t)
    return t.title() if t else "—"


@app.template_filter("codigo_puerto")
def codigo_puerto(p):
    t = (p or "").upper().strip()
    return CODIGOS_PUERTO.get(t) or re.sub(r"[^A-Z]", "", t)[:3] or "—"


def _naviera_corta(nombre, n=20):
    nombre = re.sub(r"\b(S\.?A\.?( DE C\.?V\.?)?|SA DE CV|LTD|CORPORATION|SHIPPING|MEXICO|AG|INC|LIMITED|\(PRIVATE\))\b\.?", "", nombre or "").strip(" ,.-")
    nombre = nombre.title() if nombre else "—"
    return nombre if len(nombre) <= n else nombre[:n - 1].rstrip() + "…"


def _fecha_corta(d, con_anio=True):
    if not d:
        return "—"
    return f"{d.day} {_MESES_CORTOS[d.month - 1]}" + (f" {d.year}" if con_anio else "")


def _nombre_asignado(valor):
    """Nombres reales del vendedor/desarrollador asignados (sin cuentas genéricas)."""
    genericos = {"AV2 VENTAS", "AV2VENTAS", "VENDEDOR VIRTUAL", "AV2 CUSTOMER", "AV2CUSTOMER"}
    partes = []
    for p in (valor or "").split(","):
        t = re.sub(r"\s+", " ", re.sub(r"[-_]+", " ", p)).strip()
        if t and t.upper() not in genericos:
            partes.append(t.title())
    return ", ".join(partes) or None


def arbol_plaza_vendedor_cliente(clientes, columna_de, monto_de, plaza_de, vendedor_de, cliente_de):
    """Agrupa clientes en plaza → vendedor → cliente, sumando por columna un
    monto y el número de clientes. Cada nodo: nombre, cols {clave: {monto, n}},
    total {monto, n} e hijos (ordenados por monto total descendente)."""
    def nodo(nombre):
        return {"nombre": nombre, "cols": {}, "total": {"monto": 0.0, "n": 0}, "hijos": {}}

    def sumar(n, col, monto):
        celda = n["cols"].setdefault(col, {"monto": 0.0, "n": 0})
        celda["monto"] += monto
        celda["n"] += 1
        n["total"]["monto"] += monto
        n["total"]["n"] += 1

    raiz = nodo("Total")
    for c in clientes:
        col, monto = columna_de(c), monto_de(c)
        if col is None:
            continue
        p = raiz["hijos"].setdefault(plaza_de(c) or "Sin plaza", nodo(plaza_de(c) or "Sin plaza"))
        v = p["hijos"].setdefault(vendedor_de(c) or "Sin vendedor", nodo(vendedor_de(c) or "Sin vendedor"))
        cl = v["hijos"].setdefault(cliente_de(c), nodo(cliente_de(c)))
        for n in (raiz, p, v, cl):
            sumar(n, col, monto)

    def ordenar(n):
        n["hijos"] = sorted((ordenar(h) for h in n["hijos"].values()), key=lambda h: -h["total"]["monto"])
        return n
    return ordenar(raiz)


def _profit_perdido_estimado(profit_por_mes, ultimo, dias_sin):
    """Ritmo de profit mensual del cliente en los 6 meses que terminan en su
    último embarque (promedio ponderado: los meses recientes pesan más, para
    seguir la tendencia) multiplicado por los meses que lleva sin cargar.
    Regresa (profit_mensual_base, profit_perdido_estimado)."""
    idx = ultimo.year * 12 + ultimo.month - 1
    ventana = [profit_por_mes.get(f"{(idx - n) // 12:04d}-{(idx - n) % 12 + 1:02d}", 0.0) for n in range(5, -1, -1)]
    pesos = range(1, 7)
    base = max(sum(v * w for v, w in zip(ventana, pesos)) / sum(pesos), 0.0)
    return base, base * dias_sin / 30.44


def clientes_por_reactivar(recurrentes=False):
    """Clientes con 2+ bookings (cualquier servicio) o 2+ importaciones en el
    último año cuyo último booking (en el Seguimiento y en reporte_bookings) fue hace más de
    DIAS_SIN_BOOKING_REACTIVACION días. Respeta la visibilidad por plaza /
    vendedor del usuario (por el vendedor asignado al cliente)."""
    hoy = datetime.now(TZ_LOCAL).date()
    db = get_db()
    # Universo: clientes con 2+ bookings en el último año en el reporte de
    # vendedores (cualquier servicio: marítimo, terrestre, aéreo...) o con
    # 2+ importaciones en el Seguimiento.
    filas = db.execute("""
        WITH seg AS (
            SELECT upper(trim(client)) AS clave, min(client) AS cliente, count(*) AS embarques, max(fecha) AS ultimo
            FROM seguimiento_importaciones
            WHERE client IS NOT NULL AND trim(client) <> '' AND fecha >= %(desde)s
            GROUP BY 1
        ),
        bk AS (
            SELECT upper(trim(cliente_servicio)) AS clave, min(cliente_servicio) AS cliente,
                   count(*) FILTER (WHERE fecha >= %(desde)s) AS bookings, max(fecha)::date AS ultimo
            FROM reporte_bookings WHERE coalesce(trim(cliente_servicio), '') <> '' GROUP BY 1
        ),
        universo AS (
            SELECT clave FROM seg WHERE embarques >= 2
            UNION SELECT clave FROM bk WHERE bookings >= 2
        )
        SELECT coalesce(seg.cliente, bk.cliente) AS cliente,
               greatest(coalesce(bk.bookings, 0), coalesce(seg.embarques, 0)) AS embarques,
               seg.ultimo AS ultimo_seguimiento, bk.ultimo AS ultimo_booking,
               ac.vendedor, ac.desarrollador
        FROM universo u
        LEFT JOIN seg ON seg.clave = u.clave
        LEFT JOIN bk ON bk.clave = u.clave
        LEFT JOIN LATERAL (
            SELECT vendedor, desarrollador FROM asignacion_de_clientes a WHERE upper(trim(a.razon_social)) = u.clave LIMIT 1
        ) ac ON true
    """, {"desde": hoy - timedelta(days=365)}).fetchall()
    plaza_por_vendedor = {normalizar(r["vendedor"]): r["plaza"] for r in db.execute("SELECT vendedor, plaza FROM catalogo_vendedores")}
    # Profit por cliente y mes (24 meses): matriz Ene-Dic del año en curso y
    # base para estimar el profit perdido mientras el cliente no carga.
    profit_mensual = {}
    for r in db.execute("""
        SELECT upper(trim(cliente_servicio)) AS clave, to_char(fecha, 'YYYY-MM') AS mes, sum(profit) AS profit
        FROM reporte_bookings WHERE fecha >= %s GROUP BY 1, 2
    """, (date(hoy.year - 2, hoy.month, 1),)).fetchall():
        profit_mensual.setdefault(r["clave"], {})[r["mes"]] = float(r["profit"] or 0)
    db.close()

    plazas_permitidas = plazas_permitidas_usuario()
    vendedor_forzado = vendedor_forzado_usuario()
    desarrollador_forzado = desarrollador_forzado_usuario()
    resultado = []
    for f in filas:
        ultimo = max(x for x in (f["ultimo_seguimiento"], f["ultimo_booking"]) if x)
        dias = (hoy - ultimo).days
        # recurrentes=True: los que SÍ han pedido booking en el último mes
        # (para la carta de servicio); si no, los que llevan más de un mes sin.
        if (dias < DIAS_SIN_BOOKING_REACTIVACION) != recurrentes:
            continue
        if plazas_permitidas is not None and plaza_por_vendedor.get(normalizar(f["vendedor"] or "")) not in plazas_permitidas:
            continue
        if vendedor_forzado and normalizar(f["vendedor"] or "") != normalizar(vendedor_forzado):
            continue
        if desarrollador_forzado and not coincide_desarrollador(desarrollador_forzado, f["desarrollador"]):
            continue
        resultado.append({
            "cliente": f["cliente"], "embarques": f["embarques"], "ultimo": ultimo, "ultimo_txt": _fecha_corta(ultimo),
            "dias_sin": dias, "vendedor": _nombre_asignado(f["vendedor"]), "desarrollador": _nombre_asignado(f["desarrollador"]),
            "plaza": plaza_por_vendedor.get(normalizar(f["vendedor"] or "")) or "",
            "vendedor_original": (f["vendedor"] or "").strip(),
            "clave": f["cliente"].strip().upper(),
        })
    for r in resultado:
        meses = profit_mensual.get(r.pop("clave"), {})
        r["profit_mes"] = [meses.get(f"{hoy.year}-{m:02d}", 0.0) for m in range(1, 13)]
        r["profit_total"] = sum(r["profit_mes"])
        r["profit_base"], r["profit_perdido"] = _profit_perdido_estimado(meses, r["ultimo"], r["dias_sin"]) if not recurrentes else (0.0, 0.0)
    resultado.sort(key=lambda r: (-r["embarques"], r["dias_sin"]))
    return resultado


def datos_informe_reactivacion(cliente):
    """Datos del informe de un cliente: rutas habituales (12 meses), actividad
    por mes y últimos embarques. Contenedor y fechas se toman primero de
    Operaciones marítimas (sincronizado con CargoLink)."""
    hoy = datetime.now(TZ_LOCAL).date()
    db = get_db()
    filas = db.execute("""
        SELECT s.fecha, s.booking, s.pol, s.pod, s.naviera, s.cantidad_contenedores_tipo AS equipo,
               coalesce(om.etd_atd, s.etd_atd) AS etd_atd, coalesce(om.ata, om.eta, s.eta_ata) AS eta_ata
        FROM seguimiento_importaciones s
        LEFT JOIN operaciones_maritima om ON om.no_booking = s.booking
        WHERE upper(trim(s.client)) = upper(trim(%s)) AND s.fecha >= %s
        ORDER BY s.fecha DESC
    """, (cliente, hoy - timedelta(days=365))).fetchall()
    asig = db.execute(
        "SELECT vendedor, desarrollador FROM asignacion_de_clientes WHERE upper(trim(razon_social)) = upper(trim(%s)) LIMIT 1",
        (cliente,),
    ).fetchone()
    ultimo_bk = db.execute(
        "SELECT max(fecha)::date AS u FROM reporte_bookings WHERE upper(trim(cliente_servicio)) = upper(trim(%s))", (cliente,),
    ).fetchone()["u"]
    db.close()
    if not filas:
        return None

    def equipo_corto(e):
        return (e or "—").replace("contenedores", "cont.").replace("contenedor", "cont.")

    rutas = {}
    for r in filas:
        clave = (_puerto_limpio(r["pol"]), _puerto_limpio(r["pod"]))
        rt = rutas.setdefault(clave, {"o": clave[0], "d": clave[1], "n": 0, "equipos": collections.Counter(),
                                      "navieras": collections.Counter(), "transitos": [], "ultima": None})
        rt["n"] += 1
        if r["equipo"]:
            rt["equipos"][equipo_corto(r["equipo"])] += 1
        if r["naviera"]:
            rt["navieras"][r["naviera"]] += 1
        if r["etd_atd"] and r["eta_ata"] and r["eta_ata"] > r["etd_atd"]:
            rt["transitos"].append((r["eta_ata"] - r["etd_atd"]).days)
        rt["ultima"] = max(rt["ultima"] or r["fecha"], r["fecha"])
    rutas = sorted(rutas.values(), key=lambda x: -x["n"])[:8]
    for rt in rutas:
        rt["equipo"] = rt["equipos"].most_common(1)[0][0] if rt["equipos"] else "—"
        rt["naviera"] = _naviera_corta(rt["navieras"].most_common(1)[0][0]) if rt["navieras"] else "—"
        rt["transito"] = f"{round(statistics.median(rt['transitos']))} días" if rt["transitos"] else "—"
        rt["ultima_txt"] = _fecha_corta(rt["ultima"])

    ultimo = max(x for x in (filas[0]["fecha"], ultimo_bk) if x)
    meses = []
    for i in range(11, -1, -1):
        anio, mes = hoy.year, hoy.month - i
        while mes <= 0:
            mes += 12
            anio -= 1
        n = sum(1 for r in filas if r["fecha"].year == anio and r["fecha"].month == mes)
        meses.append({"etq": f"{_MESES_CORTOS[mes - 1]} {str(anio)[2:]}", "n": n})
    meses_activos = len({(r["fecha"].year, r["fecha"].month) for r in filas}) or 1
    lunes = hoy - timedelta(days=hoy.weekday())
    return {
        "cliente": cliente, "rutas": rutas, "total": len(filas), "ultimo": ultimo, "ultimo_txt": _fecha_corta(ultimo),
        "dias_sin": (hoy - ultimo).days, "promedio_mes": round(len(filas) / meses_activos, 1), "meses": meses,
        "ultimos": [{
            "fecha": _fecha_corta(r["fecha"]), "booking": r["booking"] or "—",
            "ruta": f"{_puerto_limpio(r['pol'])} > {_puerto_limpio(r['pod'])}",
            "naviera": _naviera_corta(r["naviera"]), "equipo": equipo_corto(r["equipo"]), "arribo": _fecha_corta(r["eta_ata"], False),
        } for r in filas[:8]],
        "vendedor": _nombre_asignado(asig and asig["vendedor"]),
        "desarrollador": _nombre_asignado(asig and asig["desarrollador"]),
        "semana": f"{_fecha_corta(lunes, False)} al {_fecha_corta(lunes + timedelta(days=6))}",
        "generado": _fecha_corta(hoy),
    }


FASES_SERVICIO = ["Origen / Booking", "Zarpe", "Tránsito", "Pre-arribo", "Arribo", "Liberación y entrega", "Cierre"]


def servicios_vigentes_cliente(cliente):
    """Servicios en curso del cliente según el track de Seguimiento de
    Importaciones (vista track_embarques) + datos de CargoLink. La etapa del
    track se traduce a las 7 fases del recorrido que ve el cliente."""
    hoy = datetime.now(TZ_LOCAL).date()
    db = get_db()
    filas = db.execute("""
        SELECT t.no_booking, t.type, t.fecha, t.etapa, t.etd_atd, t.eta, t.ata, t.siguiente_hito, t.siguiente_fecha,
               om.origen, om.destino, om.contenedores, coalesce(om.eta, t.eta) AS eta_cl, s.pol, s.pod, s.naviera, s.contenedor
        FROM track_embarques t
        LEFT JOIN operaciones_maritima om ON om.no_booking = t.no_booking
        LEFT JOIN seguimiento_importaciones s ON s.booking = t.no_booking
        WHERE upper(trim(t.cliente)) = upper(trim(%s))
        ORDER BY coalesce(t.ata, t.eta, t.etd_atd, t.fecha) DESC
    """, (cliente,)).fetchall()
    db.close()
    servicios = []
    for f in filas:
        eta = f["ata"] or f["eta_cl"]
        etapa = f["etapa"] or ""
        # En puerto / en demora solo cuenta como vigente si arribó en los últimos
        # 30 días; los anteriores ya se entregaron aunque el track no se cerró.
        if etapa in ("En puerto", "En demora") and (not eta or (hoy - eta).days > 30):
            continue
        if etapa == "Por zarpar":
            fase = 1 if not f["etd_atd"] or f["etd_atd"] > hoy else 2
            estatus = "Por zarpar" + (f" · salida {_fecha_corta(f['etd_atd'])}" if f["etd_atd"] else " · salida por confirmar")
        elif etapa == "En tránsito":
            fase = 4 if eta and 0 <= (eta - hoy).days <= 7 else 3
            estatus = "En tránsito" + (f" · arribo estimado {_fecha_corta(eta)}" if eta else "")
        elif etapa == "En puerto":
            fase = 5 if f["ata"] and (hoy - f["ata"]).days <= 2 else 6
            estatus = "Arribó a puerto" + (f" el {_fecha_corta(f['ata'])}" if f["ata"] else "") + " · liberación y entrega"
        elif etapa == "En demora":
            fase = 6
            estatus = "En puerto · liberación y entrega del contenedor"
        else:
            fase = 1
            estatus = etapa or "En proceso"
        servicios.append({
            "booking": f["no_booking"], "tipo": "FCL" if (f["type"] or "").startswith("FCL") else "LCL" if (f["type"] or "").startswith("LCL") else (f["type"] or ""),
            "ruta": f"{_puerto_limpio(f['origen'] or f['pol'])} > {_puerto_limpio(f['destino'] or f['pod'])}",
            "contenedor": (f["contenedores"] or f["contenedor"] or "").strip() or "Por asignar",
            "naviera": _naviera_corta(f["naviera"]) if f["naviera"] else "—",
            "salida": _fecha_corta(f["etd_atd"]) if f["etd_atd"] else "Por confirmar",
            "arribo": _fecha_corta(eta) if eta else "Por confirmar",
            "fase": fase, "fase_nombre": FASES_SERVICIO[fase - 1], "estatus": estatus,
        })
    return servicios


# Tipo de servicio (segmento de la referencia) → grupo que ve el cliente en la carta.
GRUPOS_SERVICIO_CARTA = [
    ("Importación marítima", ("FCLI", "LCLI")),
    ("Exportación marítima", ("FCLE", "LCLE")),
    ("Importación aérea", ("AI",)),
    ("Exportación aérea", ("AE",)),
    ("Terrestre internacional · importación", ("FTLI", "LTLI")),
    ("Terrestre internacional · exportación", ("FTLE", "LTLE")),
    ("Terrestre nacional", ("FTL", "LTL")),
    ("Despacho aduanal", ("DA",)),
]
DIAS_SERVICIOS_RECIENTES_CARTA = 45


def servicios_cliente_por_tipo(cliente):
    """Servicios vigentes de la carta, separados por tipo de servicio: la
    importación marítima con su recorrido del track de Seguimiento, y el resto
    de los servicios con los bookings de los últimos DIAS_SERVICIOS_RECIENTES_CARTA
    días del reporte de vendedores."""
    hoy = datetime.now(TZ_LOCAL).date()
    grupos = {nombre: [] for nombre, _ in GRUPOS_SERVICIO_CARTA}
    grupo_por_codigo = {cod: nombre for nombre, cods in GRUPOS_SERVICIO_CARTA for cod in cods}
    grupos["Importación marítima"] = servicios_vigentes_cliente(cliente)
    db = get_db()
    bookings = db.execute("""
        SELECT referencia, fecha, ejecutivo, vendedor FROM reporte_bookings
        WHERE upper(trim(cliente_servicio)) = upper(trim(%s)) AND fecha >= %s ORDER BY fecha DESC
    """, (cliente, hoy - timedelta(days=DIAS_SERVICIOS_RECIENTES_CARTA))).fetchall()
    db.close()
    for b in bookings:
        codigo = extraer_tipo_servicio(b["referencia"]).split("-")[0]
        grupo = grupo_por_codigo.get(codigo, "Otros servicios")
        if grupo == "Importación marítima":
            continue  # ya viene del track con su recorrido
        fecha = b["fecha"].astimezone(TZ_LOCAL).date() if b["fecha"] else None
        grupos.setdefault(grupo, []).append({
            "booking": b["referencia"], "tipo": codigo, "fecha": _fecha_corta(fecha) if fecha else "—",
            "dias": (hoy - fecha).days if fecha else None,
        })
    return [{"nombre": nombre, "servicios": lista, "recorrido": nombre == "Importación marítima"}
            for nombre, lista in grupos.items() if lista]


@app.route("/reportes/reactivacion")
@reportes_required
def reportes_reactivacion():
    """Reportes → Clientes por reactivar: lista por plaza / vendedor con la venta
    del año en curso por mes y, por cliente, el informe para enviarle (el
    vendedor elige una de las 5 propuestas)."""
    tipo = request.args.get("tipo") if request.args.get("tipo") in ("recurrentes", "resumen") else "inactivos"
    todos = clientes_por_reactivar(recurrentes=(tipo == "recurrentes"))
    plazas = sorted({c["plaza"] for c in todos if c["plaza"]})
    plaza = (request.args.get("plaza", "") or "").strip()
    if plaza not in plazas:
        plaza = ""
    con_plaza = [c for c in todos if not plaza or c["plaza"] == plaza]
    vendedores = sorted({c["vendedor_original"] for c in con_plaza if c["vendedor_original"]}, key=str.lower)
    vendedor = (request.args.get("vendedor", "") or "").strip()
    if vendedor not in vendedores:
        vendedor = ""
    clientes = [c for c in con_plaza if not vendedor or c["vendedor_original"] == vendedor]
    rangos_dias = []
    rango = ""
    arbol = None
    if tipo == "resumen":
        def rango_de(c):
            for clave, _, desde, hasta in RANGOS_DIAS_SIN_CARGA:
                if c["dias_sin"] >= desde and (hasta is None or c["dias_sin"] <= hasta):
                    return clave
            return None
        arbol = arbol_plaza_vendedor_cliente(
            clientes, rango_de, lambda c: c["profit_perdido"], lambda c: c["plaza"],
            lambda c: c["vendedor_original"], lambda c: c["cliente"],
        )
    if tipo == "inactivos":
        rango_pedido = request.args.get("dias", "")
        for clave, etiqueta, desde, hasta in RANGOS_DIAS_SIN_CARGA:
            del_rango = [c for c in clientes if c["dias_sin"] >= desde and (hasta is None or c["dias_sin"] <= hasta)]
            rangos_dias.append({"clave": clave, "etiqueta": etiqueta, "total": len(del_rango)})
            if clave == rango_pedido:
                rango, en_rango = clave, del_rango
        total_inactivos = len(clientes)
        if rango:
            clientes = en_rango
    else:
        total_inactivos = 0
    hoy = datetime.now(TZ_LOCAL).date()
    return render_template(
        "reportes_reactivacion.html", tipo=tipo, clientes=clientes, plazas=plazas, plaza=plaza, vendedores=vendedores,
        vendedor=vendedor, rangos_dias=rangos_dias, rango=rango, total_inactivos=total_inactivos, arbol=arbol,
        columnas_arbol=[(clave, etiqueta) for clave, etiqueta, _, _ in RANGOS_DIAS_SIN_CARGA],
        dias_minimos=DIAS_SIN_BOOKING_REACTIVACION, disenos=DISENOS_INFORME_REACTIVACION,
        anio=hoy.year, meses=_MESES_CORTOS, mes_actual=hoy.month,
        totales_mes=[sum(c["profit_mes"][i] for c in clientes) for i in range(12)],
        profit_perdido_total=sum(c["profit_perdido"] for c in clientes),
    )


@app.route("/reportes/reactivacion/carta")
@reportes_required
def reportes_reactivacion_carta():
    """Carta de servicio para clientes recurrentes: compromiso con el mejor
    servicio + sus servicios vigentes con su estatus (track de Seguimiento)."""
    cliente = (request.args.get("cliente", "") or "").strip()
    permitido = {normalizar(c["cliente"]) for c in clientes_por_reactivar(recurrentes=True)}
    if normalizar(cliente) not in permitido:
        flash("Ese cliente no está en tu lista de clientes recurrentes.")
        return redirect(url_for("reportes_reactivacion", tipo="recurrentes"))
    d = datos_informe_reactivacion(cliente) or {"cliente": cliente, "rutas": [], "total": 0, "promedio_mes": 0}
    hoy = datetime.now(TZ_LOCAL).date()
    d.setdefault("generado", _fecha_corta(hoy))
    grupos_servicio = servicios_cliente_por_tipo(cliente)
    return render_template(
        "informe_reactivacion/carta_recurrente.html", d=d, grupos_servicio=grupos_servicio, fases=FASES_SERVICIO,
        total_servicios=sum(len(g["servicios"]) for g in grupos_servicio), dias_recientes=DIAS_SERVICIOS_RECIENTES_CARTA,
        disenos=None, diseno=None,
    )


@app.route("/reportes/reactivacion/informe")
@reportes_required
def reportes_reactivacion_informe():
    cliente = (request.args.get("cliente", "") or "").strip()
    diseno = request.args.get("diseno", type=int) or 1
    if diseno not in dict(DISENOS_INFORME_REACTIVACION):
        diseno = 1
    # Solo clientes que el usuario puede ver y que siguen siendo candidatos.
    permitido = {normalizar(c["cliente"]) for c in clientes_por_reactivar()}
    if normalizar(cliente) not in permitido:
        flash("Ese cliente no está en tu lista de reactivación.")
        return redirect(url_for("reportes_reactivacion"))
    d = datos_informe_reactivacion(cliente)
    if d is None:
        flash("No hay embarques recientes de ese cliente para armar el informe.")
        return redirect(url_for("reportes_reactivacion"))
    return render_template(
        f"informe_reactivacion/diseno_{diseno}.html", d=d, diseno=diseno, disenos=DISENOS_INFORME_REACTIVACION,
    )


@app.route("/crm/seguimientos")
@crm_required
def crm_seguimientos():
    """Seguimientos pendientes agrupados por quien creó la tarea: la fecha de
    próxima llamada (Calls) o la fecha de compromiso (CFV / VM) que todavía
    no se marca como hecha. Misma visibilidad que CRM → Tareas."""
    db = get_db()
    plazas_permitidas = plazas_permitidas_usuario()
    vendedor_forzado = vendedor_forzado_usuario()
    nav_groups = agrupar_nav_crm("seguimientos")
    hoy = datetime.now(TZ_LOCAL).date()
    plaza_por_vendedor = {
        normalizar(r["vendedor"]): r["plaza"] for r in db.execute("SELECT vendedor, plaza FROM catalogo_vendedores")
    }
    filas = db.execute("""
        SELECT t.id, t.fecha, t.vendedor, t.tipo_contacto, t.prospecto_nombre, t.asunto, t.acuerdos, t.creado_por_user_id,
               t.llamada_persona, t.llamada_telefono, t.autorizada,
               coalesce(t.fecha_proxima_llamada, t.fecha_compromiso) AS fecha_seguimiento,
               (t.fecha_proxima_llamada IS NOT NULL) AS es_llamada,
               a.nombre AS actividad, ac.razon_social AS cliente_nombre,
               cf.nombre_firma AS creador_firma, cu.email AS creador_correo,
               coalesce(nullif(trim(cp.desarrollador_asociado), ''), nullif(trim(cp.vendedor_asociado), '')) AS creador_asociado
        FROM crm_tareas t
        JOIN crm_actividades a ON a.id = t.actividad_id
        LEFT JOIN asignacion_de_clientes ac ON ac.folio = t.cliente_folio
        LEFT JOIN crm_firmas cf ON cf.user_id = t.creado_por_user_id
        LEFT JOIN auth.users cu ON cu.id = t.creado_por_user_id
        LEFT JOIN app_user_permissions cp ON cp.user_id = t.creado_por_user_id
        WHERE t.seguimiento_hecho_en IS NULL
          AND coalesce(t.fecha_proxima_llamada, t.fecha_compromiso) IS NOT NULL
        ORDER BY coalesce(t.fecha_proxima_llamada, t.fecha_compromiso), t.id
    """).fetchall()
    db.close()

    # Visibilidad: cada quien ve los seguimientos de las tareas que ÉL creó;
    # quien tiene gente a su cargo (Vendedores / Desarrolladores permitidos
    # en Catálogos → Visualización de Plazas) ve además los de su equipo; los
    # administradores ven todo.
    usuario_id_actual = str(session.get("usuario_id") or "")
    ver_todos, ver_plaza = permisos_seguimientos(usuario_id_actual) if usuario_id_actual else (False, False)
    es_admin = bool(permisos_frescos_usuario().get("es_admin")) or ver_todos
    # "Ver seguimientos de su plaza": la plaza del vendedor de la tarea o la
    # del creador debe estar entre sus plazas permitidas.
    plazas_equipo = set(plazas_permitidas or []) if ver_plaza else set()
    equipo = {normalizar(x) for x in (vendedores_permitidos_usuario() or [])} | {
        normalizar(x) for x in (desarrolladores_permitidos_usuario() or [])
    }
    pendientes = []
    for f in filas:
        creador_nombre = f["creador_firma"] or f["creador_asociado"] or (nombre_desde_correo(f["creador_correo"]) if f["creador_correo"] else "Sin creador")
        es_propia = bool(usuario_id_actual and str(f["creado_por_user_id"] or "") == usuario_id_actual)
        if not es_propia:
            if es_admin:
                pass
            elif plazas_equipo and (
                plaza_por_vendedor.get(normalizar(f["vendedor"])) in plazas_equipo
                or plaza_por_vendedor.get(normalizar(creador_nombre)) in plazas_equipo
            ):
                pass
            elif not equipo or (normalizar(creador_nombre) not in equipo and normalizar(f["vendedor"]) not in equipo):
                continue
            elif plazas_permitidas is not None and plaza_por_vendedor.get(normalizar(f["vendedor"])) not in plazas_permitidas:
                continue
        dias = (f["fecha_seguimiento"] - hoy).days
        pendientes.append({
            **f,
            "creador_nombre": creador_nombre,
            "plaza": plaza_por_vendedor.get(normalizar(f["vendedor"])) or "",
            "contacto": f["cliente_nombre"] or f["prospecto_nombre"] or f["llamada_persona"] or "—",
            "dias": dias,
            "urgencia": "vencido" if dias < 0 else ("hoy" if dias == 0 else ("semana" if dias <= 7 else "despues")),
        })

    creadores_opciones = sorted({p["creador_nombre"] for p in pendientes}, key=normalizar)
    plazas_opciones = sorted({p["plaza"] for p in pendientes if p["plaza"]})
    creador_sel = request.args.get("creador", "").strip()
    if creador_sel not in creadores_opciones:
        creador_sel = ""
    plaza_sel = request.args.get("plaza", "").strip()
    if plaza_sel not in plazas_opciones:
        plaza_sel = ""
    if plaza_sel:
        pendientes = [p for p in pendientes if p["plaza"] == plaza_sel]
    if creador_sel:
        pendientes = [p for p in pendientes if p["creador_nombre"] == creador_sel]

    grupos = {}
    for p in pendientes:
        g = grupos.setdefault(p["creador_nombre"], {
            "creador": p["creador_nombre"], "correo": p["creador_correo"] or "",
            "filas": [], "vencido": 0, "hoy": 0, "semana": 0, "despues": 0,
        })
        g["filas"].append(p)
        g[p["urgencia"]] += 1
    grupos = sorted(grupos.values(), key=lambda g: (-g["vencido"], -g["hoy"], -g["semana"], normalizar(g["creador"])))
    totales = {k: sum(g[k] for g in grupos) for k in ("vencido", "hoy", "semana", "despues")}

    return render_template(
        "crm_seguimientos.html", nav_groups=nav_groups, titulo_pagina="Seguimientos",
        grupos=grupos, totales=totales, creadores_opciones=creadores_opciones, creador_sel=creador_sel,
        plazas_opciones=plazas_opciones, plaza_sel=plaza_sel,
    )


@app.route("/crm/seguimientos/<int:tarea_id>/hecho", methods=["POST"])
@crm_required
def crm_seguimiento_hecho(tarea_id):
    db = get_db()
    fila = db.execute("SELECT vendedor, creado_por_user_id FROM crm_tareas WHERE id = %s", (tarea_id,)).fetchone()
    es_creador = bool(fila and str(fila["creado_por_user_id"] or "") == str(session.get("usuario_id") or ""))
    if fila and (es_creador or usuario_puede_operar_tarea(fila["vendedor"])):
        deshacer = request.form.get("deshacer") == "1"
        db.execute("""
            UPDATE crm_tareas SET
                seguimiento_hecho_en = CASE WHEN %s THEN NULL ELSE now() END,
                seguimiento_hecho_por_user_id = CASE WHEN %s THEN NULL ELSE %s::uuid END
            WHERE id = %s
        """, (deshacer, deshacer, session.get("usuario_id") or None, tarea_id))
        db.commit()
    else:
        flash("No tienes permiso para actualizar este seguimiento.")
    db.close()
    return redirect(url_for("crm_seguimientos", creador=request.form.get("creador", ""), plaza=request.form.get("plaza", "")))


@app.route("/crm/tareas/<int:tarea_id>/eliminar", methods=["POST"])
@crm_required
def crm_tarea_eliminar(tarea_id):
    db = get_db()
    fila = db.execute("SELECT vendedor FROM crm_tareas WHERE id = %s", (tarea_id,)).fetchone()
    if fila and usuario_puede_operar_tarea(fila["vendedor"]):
        db.execute("DELETE FROM crm_tareas WHERE id = %s", (tarea_id,))
        db.commit()
    db.close()
    return redirect(url_for(
        "crm_tareas", mes=request.form.get("mes", ""),
        mostrar_autorizadas=request.form.get("mostrar_autorizadas", ""),
        plaza=request.form.get("plaza", ""),
        actividad=request.form.getlist("actividad_filtro"),
        vendedor=request.form.get("vendedor_filtro", ""),
        creador=request.form.get("creador_filtro", ""),
    ))


@app.route("/crm/tareas/<int:tarea_id>/editar", methods=["POST"])
@crm_required
def crm_tarea_editar(tarea_id):
    db = get_db()
    fila_actual = db.execute("SELECT vendedor FROM crm_tareas WHERE id = %s", (tarea_id,)).fetchone()
    if not fila_actual or not usuario_puede_operar_tarea(fila_actual["vendedor"]):
        db.close()
        flash("No tienes permiso para editar esta tarea.")
        return redirect(url_for(
            "crm_tareas", mes=request.form.get("mes", ""),
            mostrar_autorizadas=request.form.get("mostrar_autorizadas", ""),
        plaza=request.form.get("plaza", ""),
        actividad=request.form.getlist("actividad_filtro"),
        vendedor=request.form.get("vendedor_filtro", ""),
        creador=request.form.get("creador_filtro", ""),
        ))
    datos, error = _leer_formulario_tarea(db)
    if error:
        flash(error)
    else:
        # Editar el contenido invalida una autorización previa: el
        # Autorizador aprobó lo que leyó, no lo que se capture después.
        db.execute("""
            UPDATE crm_tareas SET
                actividad_id = %(actividad_id)s, vendedor = %(vendedor)s, fecha = %(fecha)s,
                tipo_contacto = %(tipo_contacto)s, cliente_folio = %(cliente_folio)s,
                prospecto_nombre = %(prospecto_nombre)s, asistentes = %(asistentes)s, asunto = %(asunto)s,
                acuerdos = %(acuerdos)s, responsables = %(responsables)s, fecha_compromiso = %(fecha_compromiso)s,
                llamada_persona = %(llamada_persona)s, llamada_telefono = %(llamada_telefono)s,
                fecha_proxima_llamada = %(fecha_proxima_llamada)s::date,
                -- Editar regresa la tarea a "por aprobar", salvo que quien la
                -- creó tenga "Tareas sin autorización".
                autorizada = coalesce((SELECT p.tareas_sin_autorizacion FROM app_user_permissions p WHERE p.user_id = crm_tareas.creado_por_user_id), false),
                autorizado_por_user_id = CASE WHEN coalesce((SELECT p.tareas_sin_autorizacion FROM app_user_permissions p WHERE p.user_id = crm_tareas.creado_por_user_id), false) THEN crm_tareas.creado_por_user_id END,
                autorizado_en = CASE WHEN coalesce((SELECT p.tareas_sin_autorizacion FROM app_user_permissions p WHERE p.user_id = crm_tareas.creado_por_user_id), false) THEN now() END
            WHERE id = %(tarea_id)s
        """, {**datos, "tarea_id": tarea_id})
        db.commit()
    db.close()
    return redirect(url_for(
        "crm_tareas", mes=request.form.get("mes", ""),
        mostrar_autorizadas=request.form.get("mostrar_autorizadas", ""),
        plaza=request.form.get("plaza", ""),
        actividad=request.form.getlist("actividad_filtro"),
        vendedor=request.form.get("vendedor_filtro", ""),
        creador=request.form.get("creador_filtro", ""),
    ))


def construir_documento_minuta(tarea_id):
    """Arma la minuta imprimible de una tarea (Virtual Meeting / Customer
    Facing Visit): quién asistió, de qué se habló y qué se acordó, más el
    nombre de quien la elaboró — mismo criterio que las cotizaciones
    (firma capturada en crm_firmas, si no un nombre derivado del correo
    de login) para no dejarlo en blanco cuando no hay firma configurada."""
    db = get_db()
    fila = db.execute("""
        SELECT t.*, a.nombre AS actividad, ac.razon_social AS cliente_nombre,
               f.nombre_firma, f.puesto AS firma_puesto, f.telefono AS firma_telefono, f.correo AS firma_correo,
               cu.email AS creador_correo,
               crp.vendedor_asociado AS creador_vendedor_asociado, crp.desarrollador_asociado AS creador_desarrollador_asociado,
               af.nombre_firma AS autorizador_firma, au.email AS autorizador_correo
        FROM crm_tareas t
        JOIN crm_actividades a ON a.id = t.actividad_id
        LEFT JOIN asignacion_de_clientes ac ON ac.folio = t.cliente_folio
        LEFT JOIN crm_firmas f ON f.user_id = t.creado_por_user_id
        LEFT JOIN auth.users cu ON cu.id = t.creado_por_user_id
        LEFT JOIN app_user_permissions crp ON crp.user_id = t.creado_por_user_id
        LEFT JOIN crm_firmas af ON af.user_id = t.autorizado_por_user_id
        LEFT JOIN auth.users au ON au.id = t.autorizado_por_user_id
        WHERE t.id = %s
    """, (tarea_id,)).fetchone()
    db.close()
    if fila is None:
        return None

    vendedor_forzado = vendedor_forzado_usuario()
    if vendedor_forzado and normalizar(fila["vendedor"]) != normalizar(vendedor_forzado):
        return None

    plazas_permitidas = plazas_permitidas_usuario()
    if plazas_permitidas is not None:
        db2 = get_db()
        plaza = db2.execute(
            "SELECT plaza FROM catalogo_vendedores WHERE upper(trim(vendedor)) = upper(trim(%s))", (fila["vendedor"],)
        ).fetchone()
        db2.close()
        if (plaza["plaza"] if plaza else None) not in plazas_permitidas:
            return None

    nombre_creador = (
        fila["creador_vendedor_asociado"] or fila["creador_desarrollador_asociado"]
        or quitar_titulo(fila["nombre_firma"]) or nombre_desde_correo(fila["creador_correo"]) or fila["vendedor"]
    )
    contacto_nombre = fila["cliente_nombre"] if fila["tipo_contacto"] == "cliente" else fila["prospecto_nombre"]
    nombre_autorizador = (
        (fila["autorizador_firma"] or nombre_desde_correo(fila["autorizador_correo"])) if fila["autorizada"] else None
    )

    return {
        "id": fila["id"],
        "actividad": fila["actividad"],
        "fecha": fila["fecha"],
        "fecha_larga": fecha_larga_es(fila["fecha"]),
        "vendedor": fila["vendedor"],
        "tipo_contacto": fila["tipo_contacto"],
        "contacto_nombre": contacto_nombre,
        "asunto": fila["asunto"],
        "acuerdos": fila["acuerdos"],
        "responsables": fila["responsables"],
        "fecha_compromiso": fila["fecha_compromiso"],
        "fecha_compromiso_larga": fecha_larga_es(fila["fecha_compromiso"]) if fila["fecha_compromiso"] else None,
        "asistentes": json.loads(fila["asistentes"] or "[]"),
        "nombre_creador": nombre_creador,
        "firma_puesto": fila["firma_puesto"],
        "firma_telefono": fila["firma_telefono"],
        "firma_correo": fila["firma_correo"] or fila["creador_correo"],
        "autorizada": fila["autorizada"],
        "autorizado_en": fila["autorizado_en"],
        "nombre_autorizador": nombre_autorizador,
    }


@app.route("/crm/tareas/<int:tarea_id>/vista")
@crm_required
def crm_tarea_vista(tarea_id):
    doc = construir_documento_minuta(tarea_id)
    if doc is None:
        flash("Tarea no encontrada.")
        return redirect(url_for("crm_tareas"))
    return render_template(
        "crm_tarea_vista.html", doc=doc, tarea_id=tarea_id,
        puede_autorizar_minutas=usuario_puede_autorizar_minutas(),
    )


@app.route("/crm/tareas/<int:tarea_id>/autorizar", methods=["POST"])
@crm_required
def crm_tarea_autorizar(tarea_id):
    """Marca una minuta como autorizada: solo entonces cuenta para el
    Achieved de Customer Facing Visit / Virtual Meeting en el Scorecard de
    Resultados (ver el conteo de tareas_autorizadas en
    construir_inicio_crm). Requiere el permiso Autorizador de Minutas
    (Catálogos → Permisos de Usuario) — no basta con acceso a CRM."""
    if not usuario_puede_autorizar_minutas():
        flash("No tienes permiso para autorizar minutas.")
        return redirect(url_for("crm_tarea_vista", tarea_id=tarea_id))
    db = get_db()
    fila = db.execute("SELECT vendedor FROM crm_tareas WHERE id = %s", (tarea_id,)).fetchone()
    if fila and usuario_puede_operar_tarea(fila["vendedor"]):
        db.execute(
            "UPDATE crm_tareas SET autorizada = true, autorizado_por_user_id = %s, autorizado_en = now() WHERE id = %s",
            (session.get("usuario_id") or None, tarea_id),
        )
        db.commit()
    db.close()
    return redirect(url_for("crm_tarea_vista", tarea_id=tarea_id))


@app.route("/crm/tareas/<int:tarea_id>/pdf")
@crm_required
def crm_tarea_pdf(tarea_id):
    doc = construir_documento_minuta(tarea_id)
    if doc is None:
        flash("Tarea no encontrada.")
        return redirect(url_for("crm_tareas"))

    html = render_template("crm_tarea_pdf.html", doc=doc)
    buffer = io.BytesIO()
    resultado = pisa.CreatePDF(src=html, dest=buffer, encoding="utf-8")
    if resultado.err:
        flash("No se pudo generar el PDF de la minuta.")
        return redirect(url_for("crm_tarea_vista", tarea_id=tarea_id))
    buffer.seek(0)
    return send_file(
        buffer, as_attachment=True, download_name=f"Minuta_{doc['id']}_{doc['fecha']}.pdf",
        mimetype="application/pdf",
    )


@app.route("/catalogos")
@catalogos_required
def catalogos():
    return render_template("catalogos.html")


PERMISOS_LISTA = [
    ("puede_ver_ventas", "Información de Ventas"),
    ("puede_ver_reportes", "Reportes"),
    ("puede_comisiones", "Comisiones"),
    ("puede_ver_crm", "CRM"),
    ("puede_pricing", "Pricing"),
    ("puede_transporte_terrestre", "Transporte Terrestre Internacional"),
    ("puede_transporte_nacional", "Transporte Nacional"),
    ("puede_ver_catalogos", "Catálogos"),
    ("puede_actualizar", "Actualizar"),
    ("puede_autorizar_minutas", "Autorizador de Minutas"),
    ("tareas_sin_autorizacion", "Tareas sin autorización"),
    ("ver_seguimientos_todos", "Ver seguimientos de todos"),
    ("ver_seguimientos_plaza", "Ver seguimientos de su plaza"),
    ("puede_ver_administracion", "Administración"),
    ("puede_ver_antiguedad_saldos", "Antigüedad de Saldos"),
]


@app.route("/catalogos/permisos-actualizar")
@admin_required
def permisos_actualizar():
    db = get_db()
    filas = db.execute(
        """
        SELECT u.id, u.email,
            coalesce(p.es_admin, false) AS es_admin,
            coalesce(p.puede_actualizar, false) AS puede_actualizar,
            coalesce(p.puede_comisiones, false) AS puede_comisiones,
            coalesce(p.puede_ver_ventas, true) AS puede_ver_ventas,
            coalesce(p.puede_ver_reportes, true) AS puede_ver_reportes,
            coalesce(p.puede_ver_catalogos, false) AS puede_ver_catalogos,
            coalesce(p.puede_ver_crm, false) AS puede_ver_crm,
            coalesce(p.puede_pricing, false) AS puede_pricing,
            coalesce(p.puede_transporte_terrestre, false) AS puede_transporte_terrestre,
            coalesce(p.puede_transporte_nacional, false) AS puede_transporte_nacional,
            coalesce(p.puede_autorizar_minutas, false) AS puede_autorizar_minutas,
            coalesce(p.puede_ver_administracion, false) AS puede_ver_administracion,
            coalesce(p.puede_ver_antiguedad_saldos, false) AS puede_ver_antiguedad_saldos,
            coalesce(p.tareas_sin_autorizacion, false) AS tareas_sin_autorizacion,
            coalesce(p.ver_seguimientos_todos, false) AS ver_seguimientos_todos,
            coalesce(p.ver_seguimientos_plaza, false) AS ver_seguimientos_plaza
        FROM auth.users u
        LEFT JOIN public.app_user_permissions p ON p.user_id = u.id
        ORDER BY u.email
        """
    ).fetchall()
    db.close()
    return render_template("permisos_actualizar.html", filas=filas, permisos_lista=PERMISOS_LISTA)


@app.route("/catalogos/permisos-actualizar/<uuid:user_id>/guardar", methods=["POST"])
@admin_required
def permisos_actualizar_guardar(user_id):
    """Guarda de una sola vez todos los permisos de un usuario, desde la
    ventana de edición (antes cada círculo de la tabla cambiaba un permiso
    al instante con un clic, y era fácil cambiar uno por error). Los nombres
    de columna salen de PERMISOS_LISTA, nunca del formulario."""
    marcados = set(request.form.getlist("permisos"))
    campos = [campo for campo, _ in PERMISOS_LISTA]
    valores = [campo in marcados for campo in campos]

    db = get_db()
    usuario = db.execute("SELECT email FROM auth.users WHERE id = %s", (str(user_id),)).fetchone()
    if usuario is None:
        db.close()
        flash("Usuario no encontrado.")
        return redirect(url_for("permisos_actualizar"))
    db.execute(
        f"""
        INSERT INTO app_user_permissions (user_id, {', '.join(campos)})
        VALUES (%s, {', '.join(['%s'] * len(campos))})
        ON CONFLICT (user_id) DO UPDATE SET
            {', '.join(f'{c} = EXCLUDED.{c}' for c in campos)}, updated_at = now()
        """,
        (str(user_id), *valores),
    )
    db.commit()
    db.close()
    etiquetas = [etiqueta for (campo, etiqueta), v in zip(PERMISOS_LISTA, valores) if v]
    flash(f"Permisos de {usuario['email']} actualizados: {', '.join(etiquetas) if etiquetas else 'sin acceso a ningún módulo'}.")
    return redirect(url_for("permisos_actualizar"))


@app.route("/catalogos/firmas-cotizacion")
@admin_required
def firmas_cotizacion():
    db = get_db()
    filas = db.execute(
        """
        SELECT u.id, u.email, f.nombre_firma, f.puesto, f.telefono, f.correo
        FROM auth.users u
        LEFT JOIN public.crm_firmas f ON f.user_id = u.id
        ORDER BY u.email
        """
    ).fetchall()
    db.close()
    return render_template("firmas_cotizacion.html", filas=filas)


@app.route("/catalogos/firmas-cotizacion/<uuid:user_id>/guardar", methods=["POST"])
@admin_required
def firmas_cotizacion_guardar(user_id):
    nombre_firma = request.form.get("nombre_firma", "").strip()[:120]
    puesto = request.form.get("puesto", "").strip()[:120]
    telefono = request.form.get("telefono", "").strip()[:40]
    correo = request.form.get("correo", "").strip()[:120]
    db = get_db()
    db.execute(
        """
        INSERT INTO crm_firmas (user_id, nombre_firma, puesto, telefono, correo)
        VALUES (%s, %s, %s, %s, %s)
        ON CONFLICT (user_id) DO UPDATE SET
            nombre_firma = EXCLUDED.nombre_firma, puesto = EXCLUDED.puesto,
            telefono = EXCLUDED.telefono, correo = EXCLUDED.correo, updated_at = now()
        """,
        (str(user_id), nombre_firma, puesto, telefono, correo),
    )
    db.commit()
    db.close()
    flash("Firma guardada.")
    return redirect(url_for("firmas_cotizacion"))


@app.route("/catalogos/crm-plazas")
@admin_required
def crm_plazas():
    habilitadas = plazas_con_crm_habilitado()
    filas = [{"plaza": p, "habilitada": p in habilitadas} for p in get_plazas_catalogo()]
    return render_template("crm_plazas.html", filas=filas)


@app.route("/catalogos/crm-plazas/toggle", methods=["POST"])
@admin_required
def crm_plazas_toggle():
    plaza = request.form.get("plaza", "").strip()
    if not plaza:
        flash("Plaza inválida.")
        return redirect(url_for("crm_plazas"))
    db = get_db()
    if request.form.get("valor") == "1":
        db.execute("INSERT INTO crm_plazas_habilitadas (plaza) VALUES (%s) ON CONFLICT (plaza) DO NOTHING", (plaza,))
    else:
        db.execute("DELETE FROM crm_plazas_habilitadas WHERE plaza = %s", (plaza,))
    db.commit()
    db.close()
    return redirect(url_for("crm_plazas"))


def get_plazas_catalogo():
    """Todas las plazas conocidas (unión de catalogo_vendedores y
    catalogo_desarrolladores), para poblar los checkboxes de visibilidad."""
    db = get_db()
    filas_v = db.execute("SELECT DISTINCT plaza FROM catalogo_vendedores").fetchall()
    filas_d = db.execute("SELECT DISTINCT plaza FROM catalogo_desarrolladores").fetchall()
    db.close()
    plazas = {f["plaza"] for f in filas_v if f["plaza"]} | {f["plaza"] for f in filas_d if f["plaza"]}
    return sorted(plazas)


@app.route("/catalogos/visibilidad-plazas")
@admin_required
def visibilidad_plazas():
    db = get_db()
    usuarios_filas = db.execute(
        """
        SELECT u.id, u.email,
            coalesce(p.es_admin, false) AS es_admin,
            p.tipo_usuario,
            coalesce(p.todas_las_plazas, false) AS todas_las_plazas,
            coalesce(p.solo_su_informacion, false) AS solo_su_informacion,
            p.vendedor_asociado, p.cotizaciones_creador_extra,
            coalesce(p.solo_su_informacion_desarrollador, false) AS solo_su_informacion_desarrollador,
            p.desarrollador_asociado,
            coalesce(p.cotizaciones_solo_propias, false) AS cotizaciones_solo_propias
        FROM auth.users u
        LEFT JOIN public.app_user_permissions p ON p.user_id = u.id
        ORDER BY u.email
        """
    ).fetchall()
    plazas_por_usuario = {}
    for r in db.execute("SELECT user_id, plaza FROM app_user_plazas ORDER BY plaza"):
        plazas_por_usuario.setdefault(str(r["user_id"]), []).append(r["plaza"])
    vendedores_permitidos_por_usuario = {}
    for r in db.execute("SELECT user_id, vendedor FROM app_user_vendedores_permitidos ORDER BY vendedor"):
        vendedores_permitidos_por_usuario.setdefault(str(r["user_id"]), []).append(r["vendedor"])
    desarrolladores_permitidos_por_usuario = {}
    for r in db.execute("SELECT user_id, desarrollador FROM app_user_desarrolladores_permitidos ORDER BY desarrollador"):
        desarrolladores_permitidos_por_usuario.setdefault(str(r["user_id"]), []).append(r["desarrollador"])
    db.close()

    filas = []
    for u in usuarios_filas:
        filas.append({
            "id": u["id"],
            "email": u["email"],
            "es_admin": u["es_admin"],
            "tipo_usuario": u["tipo_usuario"],
            "todas_las_plazas": u["todas_las_plazas"],
            "solo_su_informacion": u["solo_su_informacion"],
            "vendedor_asociado": u["vendedor_asociado"],
            "cotizaciones_creador_extra": u["cotizaciones_creador_extra"],
            "solo_su_informacion_desarrollador": u["solo_su_informacion_desarrollador"],
            "desarrollador_asociado": u["desarrollador_asociado"],
            "cotizaciones_solo_propias": u["cotizaciones_solo_propias"],
            "plazas": plazas_por_usuario.get(str(u["id"]), []),
            "vendedores_permitidos": vendedores_permitidos_por_usuario.get(str(u["id"]), []),
            "desarrolladores_permitidos": desarrolladores_permitidos_por_usuario.get(str(u["id"]), []),
        })
    return render_template("visibilidad_plazas.html", filas=filas)


@app.route("/catalogos/visibilidad-plazas/<uuid:user_id>/editar", methods=["GET", "POST"])
@admin_required
def visibilidad_plazas_editar(user_id):
    db = get_db()
    usuario = db.execute("SELECT id, email FROM auth.users WHERE id = %s", (str(user_id),)).fetchone()
    if usuario is None:
        db.close()
        return "No encontrado", 404

    if request.method == "POST":
        tipo_usuario = request.form.get("tipo_usuario", "").strip()
        todas_las_plazas = request.form.get("todas_las_plazas") == "on"
        plazas_seleccionadas = request.form.getlist("plazas")
        solo_su_informacion = request.form.get("solo_su_informacion") == "on"
        vendedor_asociado = request.form.get("vendedor_asociado", "").strip()
        cotizaciones_creador_extra = request.form.get("cotizaciones_creador_extra", "").strip()
        solo_su_informacion_desarrollador = request.form.get("solo_su_informacion_desarrollador") == "on"
        desarrollador_asociado = request.form.get("desarrollador_asociado", "").strip()
        cotizaciones_solo_propias = request.form.get("cotizaciones_solo_propias") == "on"
        vendedores_permitidos_sel = request.form.getlist("vendedores_permitidos")
        desarrolladores_permitidos_sel = request.form.getlist("desarrolladores_permitidos")
        vendedores_validos = {v["vendedor"] for v in db.execute("SELECT vendedor FROM catalogo_vendedores")}
        desarrolladores_validos = {d["desarrollador"] for d in db.execute("SELECT desarrollador FROM catalogo_desarrolladores")}
        correos_validos = {u["email"].lower() for u in db.execute("SELECT email FROM auth.users")}
        if not todas_las_plazas and not plazas_seleccionadas:
            flash('Selecciona al menos una plaza, o marca "Todas las plazas".')
        elif solo_su_informacion and vendedor_asociado not in vendedores_validos:
            flash('Para marcar "Solo ver su información", elige un vendedor del catálogo.')
        elif cotizaciones_creador_extra and cotizaciones_creador_extra.lower() not in correos_validos:
            flash("La persona extra de Cotizaciones debe ser un usuario con acceso a la app.")
        elif solo_su_informacion_desarrollador and desarrollador_asociado not in desarrolladores_validos:
            flash('Para marcar "Solo ver sus cuentas", elige un desarrollador del catálogo.')
        elif not set(vendedores_permitidos_sel) <= vendedores_validos:
            flash("Uno de los vendedores permitidos no existe en el catálogo.")
        elif not set(desarrolladores_permitidos_sel) <= desarrolladores_validos:
            flash("Uno de los desarrolladores permitidos no existe en el catálogo.")
        else:
            db.execute(
                """
                INSERT INTO app_user_permissions (
                    user_id, tipo_usuario, todas_las_plazas, solo_su_informacion, vendedor_asociado, cotizaciones_creador_extra,
                    solo_su_informacion_desarrollador, desarrollador_asociado, cotizaciones_solo_propias
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (user_id) DO UPDATE SET
                    tipo_usuario = EXCLUDED.tipo_usuario,
                    todas_las_plazas = EXCLUDED.todas_las_plazas,
                    solo_su_informacion = EXCLUDED.solo_su_informacion,
                    vendedor_asociado = EXCLUDED.vendedor_asociado,
                    cotizaciones_creador_extra = EXCLUDED.cotizaciones_creador_extra,
                    solo_su_informacion_desarrollador = EXCLUDED.solo_su_informacion_desarrollador,
                    desarrollador_asociado = EXCLUDED.desarrollador_asociado,
                    cotizaciones_solo_propias = EXCLUDED.cotizaciones_solo_propias,
                    updated_at = now()
                """,
                (str(user_id), tipo_usuario or None, todas_las_plazas, solo_su_informacion, vendedor_asociado or None,
                 cotizaciones_creador_extra or None, solo_su_informacion_desarrollador, desarrollador_asociado or None,
                 cotizaciones_solo_propias),
            )
            db.execute("DELETE FROM app_user_plazas WHERE user_id = %s", (str(user_id),))
            if not todas_las_plazas:
                for plaza in plazas_seleccionadas:
                    db.execute(
                        "INSERT INTO app_user_plazas (user_id, plaza) VALUES (%s, %s)",
                        (str(user_id), plaza),
                    )
            db.execute("DELETE FROM app_user_vendedores_permitidos WHERE user_id = %s", (str(user_id),))
            for vendedor in vendedores_permitidos_sel:
                db.execute(
                    "INSERT INTO app_user_vendedores_permitidos (user_id, vendedor) VALUES (%s, %s)",
                    (str(user_id), vendedor),
                )
            db.execute("DELETE FROM app_user_desarrolladores_permitidos WHERE user_id = %s", (str(user_id),))
            for desarrollador in desarrolladores_permitidos_sel:
                db.execute(
                    "INSERT INTO app_user_desarrolladores_permitidos (user_id, desarrollador) VALUES (%s, %s)",
                    (str(user_id), desarrollador),
                )
            db.commit()
            db.close()
            return redirect(url_for("visibilidad_plazas"))

    plazas_actuales = {r["plaza"] for r in db.execute("SELECT plaza FROM app_user_plazas WHERE user_id = %s", (str(user_id),))}
    vendedores_permitidos_actuales = {
        r["vendedor"] for r in db.execute(
            "SELECT vendedor FROM app_user_vendedores_permitidos WHERE user_id = %s", (str(user_id),)
        )
    }
    desarrolladores_permitidos_actuales = {
        r["desarrollador"] for r in db.execute(
            "SELECT desarrollador FROM app_user_desarrolladores_permitidos WHERE user_id = %s", (str(user_id),)
        )
    }
    permisos_actuales = db.execute(
        "SELECT tipo_usuario, coalesce(todas_las_plazas, false) AS todas_las_plazas, "
        "coalesce(solo_su_informacion, false) AS solo_su_informacion, vendedor_asociado, cotizaciones_creador_extra, "
        "coalesce(solo_su_informacion_desarrollador, false) AS solo_su_informacion_desarrollador, desarrollador_asociado, "
        "coalesce(cotizaciones_solo_propias, false) AS cotizaciones_solo_propias "
        "FROM app_user_permissions WHERE user_id = %s", (str(user_id),)
    ).fetchone()
    vendedores_catalogo = [v["vendedor"] for v in db.execute("SELECT vendedor FROM catalogo_vendedores ORDER BY vendedor")]
    desarrolladores_catalogo = [d["desarrollador"] for d in db.execute("SELECT desarrollador FROM catalogo_desarrolladores ORDER BY desarrollador")]
    usuarios_catalogo = [u["email"] for u in db.execute("SELECT email FROM auth.users ORDER BY email")]
    db.close()
    return render_template(
        "visibilidad_plazas_editar.html",
        usuario=usuario,
        plazas_catalogo=get_plazas_catalogo(),
        plazas_actuales=plazas_actuales,
        tipo_usuario_actual=(permisos_actuales["tipo_usuario"] if permisos_actuales else None) or "",
        sin_restriccion=bool(permisos_actuales and permisos_actuales["todas_las_plazas"]),
        solo_su_informacion_actual=bool(permisos_actuales and permisos_actuales["solo_su_informacion"]),
        vendedor_asociado_actual=(permisos_actuales["vendedor_asociado"] if permisos_actuales else None),
        cotizaciones_creador_extra_actual=(permisos_actuales["cotizaciones_creador_extra"] if permisos_actuales else None),
        solo_su_informacion_desarrollador_actual=bool(permisos_actuales and permisos_actuales["solo_su_informacion_desarrollador"]),
        desarrollador_asociado_actual=(permisos_actuales["desarrollador_asociado"] if permisos_actuales else None),
        cotizaciones_solo_propias_actual=bool(permisos_actuales and permisos_actuales["cotizaciones_solo_propias"]),
        vendedores_catalogo=vendedores_catalogo,
        desarrolladores_catalogo=desarrolladores_catalogo,
        usuarios_catalogo=usuarios_catalogo,
        vendedores_permitidos_actuales=vendedores_permitidos_actuales,
        desarrolladores_permitidos_actuales=desarrolladores_permitidos_actuales,
    )


@app.route("/catalogos/actividad-usuarios")
@admin_required
def actividad_usuarios():
    db = get_db()
    filas = db.execute(
        "SELECT usuario, fecha_hora FROM registro_ingresos ORDER BY fecha_hora DESC LIMIT 500"
    ).fetchall()
    db.close()
    ingresos = [
        {"usuario": f["usuario"], "fecha_hora": f["fecha_hora"].astimezone(TZ_LOCAL).strftime("%d/%m/%Y %H:%M")}
        for f in filas
    ]
    return render_template("actividad_usuarios.html", ingresos=ingresos)


SUPABASE_DB_LIMIT_MB = float(os.environ.get("SUPABASE_DB_LIMIT_MB", "500"))


@app.route("/catalogos/almacenamiento")
@admin_required
def almacenamiento_bd():
    db = get_db()
    total = db.execute(
        "SELECT pg_database_size(current_database()) AS bytes, "
        "pg_size_pretty(pg_database_size(current_database())) AS legible"
    ).fetchone()
    tablas_filas = db.execute("""
        SELECT relname AS tabla,
               pg_total_relation_size(relid) AS bytes,
               pg_size_pretty(pg_total_relation_size(relid)) AS legible
        FROM pg_catalog.pg_statio_user_tables
        WHERE schemaname = 'public'
        ORDER BY bytes DESC
    """).fetchall()
    db.close()

    total_bytes = total["bytes"]
    limite_bytes = SUPABASE_DB_LIMIT_MB * 1024 * 1024
    porcentaje = round(total_bytes / limite_bytes * 100, 1) if limite_bytes else 0
    tablas = [
        {
            "tabla": t["tabla"],
            "legible": t["legible"],
            "porcentaje": round(t["bytes"] / total_bytes * 100, 1) if total_bytes else 0,
        }
        for t in tablas_filas
    ]
    return render_template(
        "almacenamiento_bd.html",
        total_legible=total["legible"],
        limite_mb=SUPABASE_DB_LIMIT_MB,
        porcentaje=porcentaje,
        tablas=tablas,
    )


@app.route("/catalogos/vendedores", methods=["GET", "POST"])
@admin_required
def catalogo_vendedores():
    db = get_db()
    if request.method == "POST":
        vendedor = request.form.get("vendedor", "").strip()
        plaza = request.form.get("plaza", "").strip()
        ocultar_detalle = request.form.get("ocultar_detalle") == "on"
        if not vendedor or not plaza:
            flash("Vendedor y Plaza son obligatorios.")
        else:
            try:
                db.execute(
                    "INSERT INTO catalogo_vendedores (vendedor, plaza, ocultar_detalle) VALUES (%s, %s, %s)",
                    (vendedor, plaza, ocultar_detalle),
                )
                db.commit()
            except psycopg.errors.UniqueViolation:
                db.rollback()
                flash("Ese Vendedor ya existe en el catálogo.")
        db.close()
        return redirect(url_for("catalogo_vendedores"))

    filas = db.execute("SELECT * FROM catalogo_vendedores ORDER BY plaza, vendedor").fetchall()
    db.close()
    return render_template("catalogo_vendedores.html", filas=filas)


@app.route("/catalogos/vendedores/<int:fila_id>/editar", methods=["GET", "POST"])
@admin_required
def catalogo_vendedores_editar(fila_id):
    db = get_db()
    if request.method == "POST":
        vendedor = request.form.get("vendedor", "").strip()
        plaza = request.form.get("plaza", "").strip()
        ocultar_detalle = request.form.get("ocultar_detalle") == "on"
        if not vendedor or not plaza:
            flash("Vendedor y Plaza son obligatorios.")
        else:
            try:
                db.execute(
                    "UPDATE catalogo_vendedores SET vendedor = %s, plaza = %s, ocultar_detalle = %s WHERE id = %s",
                    (vendedor, plaza, ocultar_detalle, fila_id),
                )
                db.commit()
            except psycopg.errors.UniqueViolation:
                db.rollback()
                flash("Ese Vendedor ya existe en el catálogo.")
            db.close()
            return redirect(url_for("catalogo_vendedores"))

    fila = db.execute("SELECT * FROM catalogo_vendedores WHERE id = %s", (fila_id,)).fetchone()
    db.close()
    if fila is None:
        return "No encontrado", 404
    return render_template("catalogo_vendedores_editar.html", fila=fila)


@app.route("/catalogos/vendedores/<int:fila_id>/eliminar", methods=["POST"])
@admin_required
def catalogo_vendedores_eliminar(fila_id):
    db = get_db()
    db.execute("DELETE FROM catalogo_vendedores WHERE id = %s", (fila_id,))
    db.commit()
    db.close()
    return redirect(url_for("catalogo_vendedores"))


@app.route("/catalogos/desarrolladores", methods=["GET", "POST"])
@admin_required
def catalogo_desarrolladores():
    db = get_db()
    if request.method == "POST":
        desarrollador = request.form.get("desarrollador", "").strip()
        plaza = request.form.get("plaza", "").strip()
        otros_nombres = ", ".join(n.strip() for n in request.form.get("otros_nombres", "").split(",") if n.strip()) or None
        if not desarrollador or not plaza:
            flash("Desarrollador y Plaza son obligatorios.")
        else:
            try:
                db.execute("INSERT INTO catalogo_desarrolladores (desarrollador, plaza, otros_nombres) VALUES (%s, %s, %s)", (desarrollador, plaza, otros_nombres))
                db.commit()
            except psycopg.errors.UniqueViolation:
                db.rollback()
                flash("Ese Desarrollador ya existe en el catálogo.")
        db.close()
        return redirect(url_for("catalogo_desarrolladores"))

    filas = db.execute("SELECT * FROM catalogo_desarrolladores ORDER BY plaza, desarrollador").fetchall()
    db.close()
    return render_template("catalogo_desarrolladores.html", filas=filas)


@app.route("/catalogos/desarrolladores/<int:fila_id>/editar", methods=["GET", "POST"])
@admin_required
def catalogo_desarrolladores_editar(fila_id):
    db = get_db()
    if request.method == "POST":
        desarrollador = request.form.get("desarrollador", "").strip()
        plaza = request.form.get("plaza", "").strip()
        otros_nombres = ", ".join(n.strip() for n in request.form.get("otros_nombres", "").split(",") if n.strip()) or None
        if not desarrollador or not plaza:
            flash("Desarrollador y Plaza son obligatorios.")
        else:
            try:
                db.execute(
                    "UPDATE catalogo_desarrolladores SET desarrollador = %s, plaza = %s, otros_nombres = %s WHERE id = %s",
                    (desarrollador, plaza, otros_nombres, fila_id),
                )
                db.commit()
                _CACHE_ALIAS_DESARROLLADORES["t"] = 0.0  # que el cambio aplique de inmediato
            except psycopg.errors.UniqueViolation:
                db.rollback()
                flash("Ese Desarrollador ya existe en el catálogo.")
            db.close()
            return redirect(url_for("catalogo_desarrolladores"))

    fila = db.execute("SELECT * FROM catalogo_desarrolladores WHERE id = %s", (fila_id,)).fetchone()
    db.close()
    if fila is None:
        return "No encontrado", 404
    return render_template("catalogo_desarrolladores_editar.html", fila=fila)


@app.route("/catalogos/desarrolladores/<int:fila_id>/eliminar", methods=["POST"])
@admin_required
def catalogo_desarrolladores_eliminar(fila_id):
    db = get_db()
    db.execute("DELETE FROM catalogo_desarrolladores WHERE id = %s", (fila_id,))
    db.commit()
    db.close()
    return redirect(url_for("catalogo_desarrolladores"))


def obtener_nombres_completos_clientes_cargolink():
    """{id_cliente: nombre_completo} desde el catálogo de Clientes de
    CargoLink (Catálogos → Clientes). Antigüedad de Saldos le agrega '...'
    al nombre de TODOS los clientes ahí (a veces sí es una truncación real
    a media palabra), así que para mostrar el nombre completo hay que
    traerlo de este otro catálogo."""
    usuario = (os.environ.get("CARGOLINK_USUARIO") or "").strip()
    password = (os.environ.get("CARGOLINK_PASSWORD") or "").strip()
    if not usuario or not password:
        raise RuntimeError("Faltan las variables de entorno CARGOLINK_USUARIO / CARGOLINK_PASSWORD.")

    headers = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)"}
    sesion = requests.Session()
    r_login = sesion.post(CARGOLINK_LOGIN_URL, data={"usuario": usuario, "password": password}, headers=headers, timeout=60)
    if r_login.status_code != 200 or '"activo"' not in r_login.text:
        raise RuntimeError("No se pudo iniciar sesión en CargoLink.")

    r_pagina = sesion.get(
        "https://fwd.cargolink.mx/templates/antiguedadSaldoIngreso/?m=63", headers=headers, timeout=60
    )
    match_token = re.search(r"token=([a-f0-9]{32}\d*)", r_pagina.text)
    if not match_token:
        raise RuntimeError("No se pudo obtener el token de sesión.")
    token = match_token.group(1)

    r = sesion.get(
        f"https://fwd.cargolink.mx/ws/cliente_conexion.php?token={token}&cat=api&fn=consultaClientes",
        headers=headers, timeout=60,
    )
    if r.status_code != 200:
        raise RuntimeError("Error al consultar el catálogo de Clientes en CargoLink.")
    data = r.json()

    nombres = {}
    for c in data.get("valores") or []:
        id_cliente = c.get("id_cliente")
        nombre = (c.get("alias_cliente") or c.get("razonsocial") or "").strip().strip('"').strip()
        if id_cliente and nombre:
            nombres[id_cliente] = nombre
    return nombres


def obtener_clientes_disponibles_antiguedad():
    """Clientes (id_cliente, nombre) que aparecen ahora mismo en el reporte
    de Antigüedad de Saldos de CargoLink, para elegirlos en el catálogo de
    Clientes por Pagar. El nombre se completa con el catálogo de Clientes
    de CargoLink cuando está disponible (Antigüedad de Saldos trae el
    nombre con '...' agregado, a veces sí truncado a media palabra).
    Regresa (lista, error) — si CargoLink no responde, lista viene vacía y
    error trae el mensaje."""
    try:
        reporte = descargar_antiguedad_saldos_cargolink()
    except RuntimeError as e:
        return [], str(e)

    try:
        nombres_completos = obtener_nombres_completos_clientes_cargolink()
    except RuntimeError:
        nombres_completos = {}

    db = get_db()
    correos_crm_filas = db.execute("""
        SELECT ac.razon_social, c.correo
        FROM asignacion_de_clientes ac
        JOIN crm_contacto_clientes cc ON cc.cliente_folio = ac.folio
        JOIN crm_contactos c ON c.id = cc.contacto_id
        WHERE c.correo IS NOT NULL AND c.correo <> ''
    """).fetchall()
    db.close()
    correos_crm = {}
    for f in correos_crm_filas:
        correos_crm.setdefault(normalizar(f["razon_social"]), f["correo"].strip())

    def buscar_correo_crm(nombre):
        clave = normalizar(nombre)
        for razon_norm, correo in correos_crm.items():
            if razon_norm.startswith(clave) or clave.startswith(razon_norm):
                return correo
        return None

    vistos = {}
    for f in reporte["filas"]:
        if f["id_cliente"]:
            vistos[f["id_cliente"]] = nombres_completos.get(f["id_cliente"]) or f["cliente"]
    clientes = sorted(
        ({"id_cliente": k, "nombre": v, "correo_crm": buscar_correo_crm(v)} for k, v in vistos.items()),
        key=lambda c: c["nombre"],
    )
    return clientes, None


@app.route("/catalogos/clientes-por-pagar", methods=["GET", "POST"])
@administracion_o_admin_required
def catalogo_clientes_por_pagar():
    db = get_db()
    if request.method == "POST":
        id_cliente = request.form.get("id_cliente", "").strip()
        nombre = request.form.get("nombre", "").strip()
        correo = ", ".join(normalizar_lista_correos(request.form.get("correo", "")))
        telefono = request.form.get("telefono", "").strip()
        if not id_cliente or not nombre:
            flash("Debes elegir un cliente de la lista.")
        else:
            try:
                db.execute(
                    "INSERT INTO catalogo_clientes_por_pagar (id_cliente, nombre, correo, telefono) VALUES (%s, %s, %s, %s)",
                    (id_cliente, nombre, correo or None, telefono or None),
                )
                db.commit()
            except psycopg.errors.UniqueViolation:
                db.rollback()
                flash("Ese cliente ya existe en el catálogo.")
        db.close()
        return redirect(url_for("catalogo_clientes_por_pagar"))

    filas = db.execute("SELECT * FROM catalogo_clientes_por_pagar ORDER BY nombre").fetchall()
    db.close()
    clientes_disponibles, error_clientes = obtener_clientes_disponibles_antiguedad()
    ids_ya_asociados = {f["id_cliente"] for f in filas}
    clientes_disponibles = [c for c in clientes_disponibles if c["id_cliente"] not in ids_ya_asociados]
    return render_template(
        "catalogo_clientes_por_pagar.html", filas=filas,
        clientes_disponibles=clientes_disponibles, error_clientes=error_clientes,
    )


@app.route("/catalogos/clientes-por-pagar/<int:fila_id>/editar", methods=["GET", "POST"])
@administracion_o_admin_required
def catalogo_clientes_por_pagar_editar(fila_id):
    db = get_db()
    if request.method == "POST":
        correo = ", ".join(normalizar_lista_correos(request.form.get("correo", "")))
        telefono = request.form.get("telefono", "").strip()
        db.execute(
            "UPDATE catalogo_clientes_por_pagar SET correo = %s, telefono = %s WHERE id = %s",
            (correo or None, telefono or None, fila_id),
        )
        db.commit()
        db.close()
        return redirect(url_for("catalogo_clientes_por_pagar"))

    fila = db.execute("SELECT * FROM catalogo_clientes_por_pagar WHERE id = %s", (fila_id,)).fetchone()
    db.close()
    if fila is None:
        return "No encontrado", 404
    return render_template("catalogo_clientes_por_pagar_editar.html", fila=fila)


@app.route("/catalogos/clientes-por-pagar/<int:fila_id>/eliminar", methods=["POST"])
@administracion_o_admin_required
def catalogo_clientes_por_pagar_eliminar(fila_id):
    db = get_db()
    db.execute("DELETE FROM catalogo_clientes_por_pagar WHERE id = %s", (fila_id,))
    db.commit()
    db.close()
    return redirect(url_for("catalogo_clientes_por_pagar"))


@app.route("/catalogos/presupuesto", methods=["GET", "POST"])
@admin_required
def catalogo_presupuesto():
    db = get_db()
    if request.method == "POST":
        mes = request.form.get("mes", "").strip()
        vendedor = request.form.get("vendedor", "").strip() or None
        desarrollador = request.form.get("desarrollador", "").strip() or None
        presupuesto_raw = request.form.get("presupuesto", "")
        if not mes or not presupuesto_raw:
            flash("Mes y Presupuesto son obligatorios.")
        elif not vendedor and not desarrollador:
            flash("Debes indicar al menos un Vendedor o un Desarrollador.")
        else:
            try:
                presupuesto = parse_presupuesto(presupuesto_raw)
            except ValueError:
                flash("El presupuesto debe ser un número válido.")
                presupuesto = None
            if presupuesto is not None:
                try:
                    db.execute(
                        "INSERT INTO catalogo_presupuesto (mes, vendedor, desarrollador, presupuesto) VALUES (%s, %s, %s, %s)",
                        (mes, vendedor, desarrollador, presupuesto),
                    )
                    db.commit()
                except psycopg.errors.UniqueViolation:
                    db.rollback()
                    flash("Ya existe un presupuesto para ese Mes, Vendedor y Desarrollador.")
        db.close()
        return redirect(url_for("catalogo_presupuesto"))

    filas = db.execute("SELECT * FROM catalogo_presupuesto ORDER BY mes DESC, vendedor").fetchall()
    vendedores = get_vendedores(db)
    desarrolladores = get_desarrolladores(db)
    db.close()
    return render_template(
        "catalogo_presupuesto.html", filas=filas, opciones_mes=opciones_mes(),
        mes_actual=datetime.now(TZ_LOCAL).strftime("%Y-%m"),
        vendedores=vendedores, desarrolladores=desarrolladores,
    )


@app.route("/catalogos/presupuesto/<int:fila_id>/editar", methods=["GET", "POST"])
@admin_required
def catalogo_presupuesto_editar(fila_id):
    db = get_db()
    if request.method == "POST":
        mes = request.form.get("mes", "").strip()
        vendedor = request.form.get("vendedor", "").strip() or None
        desarrollador = request.form.get("desarrollador", "").strip() or None
        presupuesto_raw = request.form.get("presupuesto", "")
        if not mes or not presupuesto_raw:
            flash("Mes y Presupuesto son obligatorios.")
        elif not vendedor and not desarrollador:
            flash("Debes indicar al menos un Vendedor o un Desarrollador.")
        else:
            try:
                presupuesto = parse_presupuesto(presupuesto_raw)
            except ValueError:
                flash("El presupuesto debe ser un número válido.")
                presupuesto = None
            if presupuesto is not None:
                try:
                    db.execute(
                        "UPDATE catalogo_presupuesto SET mes = %s, vendedor = %s, desarrollador = %s, presupuesto = %s WHERE id = %s",
                        (mes, vendedor, desarrollador, presupuesto, fila_id),
                    )
                    db.commit()
                except psycopg.errors.UniqueViolation:
                    db.rollback()
                    flash("Ya existe un presupuesto para ese Mes, Vendedor y Desarrollador.")
                db.close()
                return redirect(url_for("catalogo_presupuesto"))

    fila = db.execute("SELECT * FROM catalogo_presupuesto WHERE id = %s", (fila_id,)).fetchone()
    vendedores = get_vendedores(db)
    desarrolladores = get_desarrolladores(db)
    db.close()
    if fila is None:
        return "No encontrado", 404
    return render_template(
        "catalogo_presupuesto_editar.html", fila=fila, opciones_mes=opciones_mes(),
        vendedores=vendedores, desarrolladores=desarrolladores,
    )


@app.route("/catalogos/presupuesto/<int:fila_id>/eliminar", methods=["POST"])
@admin_required
def catalogo_presupuesto_eliminar(fila_id):
    db = get_db()
    db.execute("DELETE FROM catalogo_presupuesto WHERE id = %s", (fila_id,))
    db.commit()
    db.close()
    return redirect(url_for("catalogo_presupuesto"))


@app.route("/catalogos/presupuesto/plantilla")
@admin_required
def catalogo_presupuesto_plantilla():
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Presupuesto"
    ws.append(PRESUPUESTO_COLUMNAS)
    ws.append(["2026-07", "ARMANDO VILLANUEVA SILVA", "", 20000])
    for col_idx, ancho in enumerate([12, 30, 22, 16], start=1):
        ws.column_dimensions[chr(64 + col_idx)].width = ancho

    buffer = io.BytesIO()
    wb.save(buffer)
    buffer.seek(0)
    return send_file(
        buffer,
        as_attachment=True,
        download_name="plantilla_presupuesto.xlsx",
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


@app.route("/catalogos/presupuesto/carga_masiva", methods=["GET", "POST"])
@admin_required
def catalogo_presupuesto_carga_masiva():
    if request.method == "POST":
        archivo = request.files.get("archivo")
        if not archivo or archivo.filename == "":
            flash("Selecciona un archivo .csv o .xlsx para cargar.")
            return redirect(url_for("catalogo_presupuesto_carga_masiva"))

        nombre = archivo.filename.lower()
        try:
            if nombre.endswith(".csv"):
                filas_crudas = leer_filas_csv(archivo)
            elif nombre.endswith(".xlsx"):
                filas_crudas = leer_filas_xlsx(archivo)
            else:
                flash("Formato no soportado. Usa un archivo .csv o .xlsx.")
                return redirect(url_for("catalogo_presupuesto_carga_masiva"))
        except Exception:
            flash("No se pudo leer el archivo. Verifica que tenga las columnas mes, vendedor, desarrollador, presupuesto.")
            return redirect(url_for("catalogo_presupuesto_carga_masiva"))

        db = get_db()
        agregados = 0
        actualizados = 0
        errores = []
        for numero_fila, fila in enumerate(filas_crudas, start=2):
            mes = str(fila.get("mes") or "").strip()
            vendedor = str(fila.get("vendedor") or "").strip() or None
            desarrollador = str(fila.get("desarrollador") or "").strip() or None
            presupuesto_raw = fila.get("presupuesto")

            if not mes or presupuesto_raw in (None, ""):
                errores.append(f"Fila {numero_fila}: faltan datos obligatorios (mes o presupuesto).")
                continue
            if not vendedor and not desarrollador:
                errores.append(f"Fila {numero_fila}: debe indicar Vendedor o Desarrollador.")
                continue
            if mes not in MESES_VALIDOS:
                errores.append(f"Fila {numero_fila}: mes '{mes}' inválido, usa formato AAAA-MM.")
                continue
            try:
                presupuesto = parse_presupuesto(str(presupuesto_raw))
            except ValueError:
                errores.append(f"Fila {numero_fila}: presupuesto '{presupuesto_raw}' no es numérico.")
                continue

            existente = db.execute(
                "SELECT id FROM catalogo_presupuesto WHERE mes = %s AND coalesce(vendedor, '') = coalesce(%s, '') AND coalesce(desarrollador, '') = coalesce(%s, '')",
                (mes, vendedor, desarrollador),
            ).fetchone()
            if existente:
                db.execute("UPDATE catalogo_presupuesto SET presupuesto = %s WHERE id = %s", (presupuesto, existente["id"]))
                actualizados += 1
            else:
                db.execute(
                    "INSERT INTO catalogo_presupuesto (mes, vendedor, desarrollador, presupuesto) VALUES (%s, %s, %s, %s)",
                    (mes, vendedor, desarrollador, presupuesto),
                )
                agregados += 1

        db.commit()
        db.close()

        mensaje = f"Carga completa: {agregados} agregados, {actualizados} actualizados."
        if errores:
            mensaje += f" {len(errores)} fila(s) con errores."
        session["resultado_carga"] = {"mensaje": mensaje, "ok": not errores, "errores": errores[:50]}
        return redirect(url_for("catalogo_presupuesto_carga_masiva"))

    resultado = session.pop("resultado_carga", None)
    return render_template("catalogo_presupuesto_carga_masiva.html", resultado=resultado)


if __name__ == "__main__":
    app.config["TEMPLATES_AUTO_RELOAD"] = True
    app.run(host=os.environ.get("HOST", "127.0.0.1"), port=int(os.environ.get("PORT", 5050)), debug=False)
