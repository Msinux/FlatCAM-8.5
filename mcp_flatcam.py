#!/usr/bin/env python
# -*- coding: utf-8 -*-
# Copyright (c) 2026 Eric Champagne. Tous droits reserves.
"""FlatCAM MCP — serveur MCP in-process (stdio) pour piloter FlatCAM 8.5.

(c) Eric Champagne (2026)

Lance FlatCAM avec un serveur MCP embarque : l'application (GUI) tourne sur
le thread principal Qt, le serveur MCP tourne sur un thread daemon. Les
appels des outils MCP sont achemines vers le thread Qt par un pont
file d'attente + QTimer (Qt n'est pas thread-safe).

Usage : python mcp_flatcam.py          (serveur stdio + GUI)
        python mcp_flatcam.py --client (client de test : lance le serveur
                                         en sous-process, puis liste et
                                         appelle les outils)

Le canal MCP est stdio : l'agent externe lance FlatCAM en arriere-plan et
parle au serveur via stdin/stdout de ce processus. Un double-clic manuel
(instance sans canal MCP) ne demarre aucun serveur.
"""
import os
import sys

# Nettoyage AVANT tout import de FlatCAMApp : le module applique getopt sur
# sys.argv[1:] (FlatCAMApp.py l.66-72) et sortirait avec sys.exit(2) si des
# arguments inconnus (--mcp, --client, ...) sont presents.
_argv_backup = list(sys.argv)
sys.argv = sys.argv[:1]

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)


# ---------------------------------------------------------------------------
# Pont thread-safe MCP thread -> thread Qt
# ---------------------------------------------------------------------------
import queue
import threading

BRIDGE_TIMEOUT = 330  # s (delai max d'un appel d'outil avant erreur)


class Bridge:
    """Achemine les appels du thread MCP vers le thread Qt.

    Un job = callable ; le resultat (ou l'exception) est rapatrie par
    `box` ; l'attente est levee par un threading.Event. `drain()` (appele
    par un QTimer sur le thread Qt) execute les jobs un par un.
    """

    def __init__(self, timeout=BRIDGE_TIMEOUT):
        self.q = queue.Queue()
        self.timeout = timeout
        self.busy = False

    def call(self, fn, *args, **kwargs):
        box = {}
        done = threading.Event()

        def job():
            self.busy = True
            try:
                box["result"] = fn(*args, **kwargs)
            except Exception as exc:  # noqa: BLE001
                box["error"] = exc
            finally:
                self.busy = False
                done.set()

        self.q.put(job)
        if not done.wait(self.timeout):
            raise TimeoutError("bridge: timeout apres %ss" % self.timeout)
        if "error" in box:
            raise box["error"]
        return box.get("result")


BRIDGE = Bridge()


# ---------------------------------------------------------------------------
# Outils MCP
# ---------------------------------------------------------------------------
def build_tools(server, app_holder):
    """Enregistre tous les outils MCP sur `server`.

    Chaque outil est une fonction SYNC annotee (contrat SDK mcp 2.3.0) ;
    tout passage par l'API FlatCAM se fait via BRIDGE.call (thread Qt).
    """

    def _app():
        app = app_holder.get('app')
        if app is None:
            raise RuntimeError("FlatCAM n'est pas encore initialise")
        return app

    def _err(exc):
        return "ERREUR: %s: %s" % (type(exc).__name__, exc)

    # --- outils basiques ---------------------------------------------------

    @server.tool(name="statut", description=(
        "Etat de FlatCAM : version, nombre d'objets, liste et type des "
        "objets presents, objet actif, repertoire du projet."))
    def statut() -> str:
        try:
            app = _app()
            lines = ["version=%s" % app.version]
            names = app.collection.get_names()
            lines.append("objets=%d" % len(names))
            for n in names:
                obj = app.collection.get_by_name(n)
                lines.append("- %s (%s)" % (n, type(obj).__name__))
            act = app.collection.get_active()
            lines.append("actif=%s" % (act.options['name'] if act else "aucun"))
            return "\n".join(lines)
        except Exception as exc:  # noqa: BLE001
            return _err(exc)

    @server.tool(name="list_commands", description=(
        "Liste toutes les commandes Tcl disponibles dans FlatCAM, avec "
        "leurs aliases et leur aide."))
    def list_commands() -> str:
        try:
            app = _app()
            # Duplication exacte de register_all_commands
            # (tclCommands/__init__.py l.77-89) sans creer d'instance :
            # les modules command sont charges par tclCommands/__init__.
            commands = {}
            tcl_modules = {k: v for k, v in list(sys.modules.items())
                           if k.startswith('tclCommands.TclCommand')}
            for key, mod in tcl_modules.items():
                if key == 'tclCommands.TclCommand':
                    continue  # classe de base, pas de commande
                class_name = key.split('.')[1]
                class_type = getattr(mod, class_name)
                command_instance = class_type(app)
                for alias in command_instance.aliases:
                    commands[alias] = {
                        'help': command_instance.get_decorated_help()}
            # Commandes legacy du shell interne (setup_shell, FlatCAMApp.py)
            commands['help'] = {'help': "Affiche l'aide de toutes les "
                                        "commandes shell."}
            commands['make_docs'] = {'help': "Genere la documentation "
                                             "HTML des commandes shell."}
            out = ["commandes=%d" % len(commands)]
            for alias in sorted(commands):
                help_txt = commands[alias].get('help', '')
                first = str(help_txt).strip().splitlines()
                first = first[0] if first else ''
                out.append("- %s: %s" % (alias, first[:120]))
            return "\n".join(out)
        except Exception as exc:  # noqa: BLE001
            return _err(exc)

    @server.tool(name="exec_tcl", description=(
        "Execute du code Tcl dans l'interpretateur Tcl embarque de FlatCAM "
        "(equivalent de la console Tcl du logiciel). Retourne la valeur de "
        "retour ou l'erreur Tcl complete."))
    def exec_tcl(text: str) -> str:
        try:
            app = _app()

            def _run():
                # Pattern de exec_command_test (FlatCAMApp.py l.867-897),
                # sans effets de bord shell (pas d'append_output).
                code = str(text)
                try:
                    result = app.tcl.eval(code)
                    return "OK: %s" % result
                except Exception as exc:  # noqa: BLE001
                    try:
                        info = app.tcl.eval("set errorInfo")
                    except Exception:  # noqa: BLE001
                        info = str(exc)
                    return "ERREUR TCL: %s" % info

            return str(BRIDGE.call(_run))
        except Exception as exc:  # noqa: BLE001
            return _err(exc)

    # --- outils d'ouverture -------------------------------------------------

    _OPEN_BY_EXT = {
        '.gbr': 'gerber', '.gbp': 'gerber', '.gbl': 'gerber',
        '.gto': 'gerber', '.gts': 'gerber', '.gbs': 'gerber',
        '.drl': 'excellon', '.xln': 'excellon',
        '.nc': 'gcode', '.ngc': 'gcode', '.gc': 'gcode',
        '.svg': 'svg', '.fcinfo': 'project',
    }

    @server.tool(name="ouvrir_fichier", description=(
        "Ouvre un fichier dans FlatCAM : gerber, excellon, gcode, projet "
        "FlatCAM (.fcinfo) ou SVG. Le type est infere de l'extension ; "
        "passer `type` explicitement si l'extension est ambiguë. "
        "Retourne les objets crées (ou le message du programme)."))
    def ouvrir_fichier(chemin: str, type: str = "") -> str:
        try:
            app = _app()
            if not os.path.isfile(chemin):
                return "ERREUR: fichier introuvable: %s" % chemin
            ext = os.path.splitext(chemin)[1].lower()
            kind = type.strip().lower()
            if not kind:
                kind = _OPEN_BY_EXT.get(ext, '')
            if not kind:
                return ("ERREUR: type inconnu pour extension '%s'. "
                        "Extensions connues : %s, ou passer le parametre "
                        "`type` parmi : gerber, excellon, gcode, svg, "
                        "project." % (ext, ", ".join(sorted(_OPEN_BY_EXT))))
            before = set(app.collection.get_names())

            def _open():
                if kind == 'gerber':
                    app.open_gerber(chemin)
                elif kind == 'excellon':
                    app.open_excellon(chemin)
                elif kind == 'gcode':
                    app.open_gcode(chemin)
                elif kind == 'svg':
                    app.import_svg(chemin)
                elif kind == 'project':
                    app.open_project(chemin)
                else:
                    raise ValueError("type inconnu: %s" % kind)

            BRIDGE.call(_open)
            after = set(app.collection.get_names())
            new = sorted(after - before)
            if kind == 'project':
                return "OK: projet %s charge (%d objets au total)." % (
                    chemin, len(after))
            if new:
                return "OK: objets crees : %s" % ", ".join(new)
            return "OK: ouverture terminee (aucun nouvel objet)."
        except Exception as exc:  # noqa: BLE001
            return _err(exc)

    # --- outils de fabrication ----------------------------------------------

    @server.tool(name="generer_iso", description=(
        "Genere l'isolage (isolation routing) d'un objet Gerber : cree un "
        "objet geometry `<nom>_iso`. Equivalent de la commande Tcl "
        "cncjob/isoler. Parametres optionnels : dia (diametre outil), "
        "passes, overlap, outname, combine (bool)."))
    def generer_iso(gerber: str, dia: float = None, passes: int = None,
                    overlap: float = None, outname: str = None,
                    combine: bool = None) -> str:
        try:
            app = _app()
            obj = app.collection.get_by_name(gerber)
            if obj is None:
                return "ERREUR: objet introuvable: %s" % gerber
            from FlatCAMObj import FlatCAMGerber
            if not isinstance(obj, FlatCAMGerber):
                return "ERREUR: %s n'est pas un Gerber (%s)." % (
                    gerber, type(obj).__name__)

            def _isolate():
                # isolate() (FlatCAMObj.py l.510) gere les replis None ->
                # options interne et cree l'objet geometry lui-meme.
                return obj.isolate(dia=dia, passes=passes, overlap=overlap,
                                   outname=outname, combine=combine)

            BRIDGE.call(_isolate)
            # isolate() retourne None : determiner le nom cree par diff.
            target = outname or "%s_iso" % gerber
            if app.collection.get_by_name(target) is not None:
                return "OK: %s cree (geometry)." % target
            # Repli : nom modifie par le collection en cas de conflit.
            iso = [n for n in app.collection.get_names()
                   if n.startswith(gerber)]
            if iso:
                return "OK: %s cree (geometry)." % iso[-1]
            return "OK: isolation terminee."
        except Exception as exc:  # noqa: BLE001
            return _err(exc)

    @server.tool(name="generer_nc_drill", description=(
        "Genere un job CNC de perçage depuis un objet Excellon (equivalent "
        "de la commande Tcl drillcncjob). Parametres optionnels : outname, "
        "z_cut, z_move, feedrate, spindlespeed, toolchange (bool), tools "
        "(liste de noms d'outils, sinon tous)."))
    def generer_nc_drill(excellon: str, outname: str = None,
                         z_cut: float = None, z_move: float = None,
                         feedrate: float = None, spindlespeed: int = None,
                         toolchange: bool = None, tools: list = None) -> str:
        try:
            app = _app()
            obj = app.collection.get_by_name(excellon)
            if obj is None:
                return "ERREUR: objet introuvable: %s" % excellon
            from FlatCAMObj import FlatCAMExcellon
            if not isinstance(obj, FlatCAMExcellon):
                return "ERREUR: %s n'est pas un Excellon (%s)." % (
                    excellon, type(obj).__name__)
            if outname is None:
                outname = excellon + "_cnc"

            def _run():
                # Replique exacte de TclCommandDrillcncjob.execute
                # (l.47-84) : job_init est appele par new_object avec
                # (job_obj, app) ; generate_from_excellon_by_tool est une
                # methode du cncjob, calcul pur (camlib.py l.3087).
                def job_init(job_obj, _app):
                    job_obj.z_cut = (z_cut if z_cut is not None
                                     else obj.options["drillz"])
                    job_obj.z_move = (z_move if z_move is not None
                                      else obj.options["travelz"])
                    job_obj.feedrate = (feedrate if feedrate is not None
                                        else obj.options["feedrate"])
                    job_obj.spindlespeed = spindlespeed  # None si absent
                    tc = bool(toolchange) if toolchange is not None else False
                    t = 'all' if not tools else ','.join(tools)
                    job_obj.generate_from_excellon_by_tool(obj, t, tc)
                    job_obj.gcode_parse()
                    job_obj.create_geometry()

                app.new_object("cncjob", outname, job_init)
                return outname

            BRIDGE.call(_run)
            return "OK: %s cree (cncjob)." % outname
        except Exception as exc:  # noqa: BLE001
            return _err(exc)

    @server.tool(name="generer_nc_routage", description=(
        "Genere un job CNC de routage depuis un objet Geometry (equivalent "
        "de la commande Tcl cncjob). Appelle generatecncjob() avec "
        "use_thread=False (synchrone). Parametres optionnels : outname, "
        "z_cut, z_move, feedrate, tooldia, spindlespeed, multidepth, "
        "depthperpass."))
    def generer_nc_routage(geometry: str, outname: str = None,
                           z_cut: float = None, z_move: float = None,
                           feedrate: float = None, tooldia: float = None,
                           spindlespeed: int = None,
                           multidepth: bool = None,
                           depthperpass: float = None) -> str:
        try:
            app = _app()
            obj = app.collection.get_by_name(geometry)
            if obj is None:
                return "ERREUR: objet introuvable: %s" % geometry
            from FlatCAMObj import FlatCAMGeometry
            if not isinstance(obj, FlatCAMGeometry):
                return "ERREUR: %s n'est pas une Geometry (%s)." % (
                    geometry, type(obj).__name__)

            def _run():
                # Replique exacte de TclCommandCncjob.execute (l.56-79) :
                # generatecncjob gere tous les replis None -> options.
                return obj.generatecncjob(
                    use_thread=False, z_cut=z_cut, z_move=z_move,
                    feedrate=feedrate, tooldia=tooldia, outname=outname,
                    spindlespeed=spindlespeed, multidepth=multidepth,
                    depthperpass=depthperpass)

            BRIDGE.call(_run)
            target = outname or (geometry + "_cnc")
            if app.collection.get_by_name(target) is not None:
                return "OK: %s cree (cncjob)." % target
            cnc = [n for n in app.collection.get_names()
                   if n.startswith(geometry) and n != geometry]
            if cnc:
                return "OK: %s cree (cncjob)." % cnc[-1]
            return "OK: job CNC genere."
        except Exception as exc:  # noqa: BLE001
            return _err(exc)

    # --- outils utilitaires --------------------------------------------------

    @server.tool(name="exporter_gcode", description=(
        "Exporte un objet cncjob (Geometry) vers un fichier G-code."))
    def exporter_gcode(objet: str, fichier: str) -> str:
        try:
            app = _app()
            obj = app.collection.get_by_name(objet)
            if obj is None:
                return "ERREUR: objet introuvable: %s" % objet
            if not hasattr(obj, 'export_gcode'):
                return "ERREUR: %s ne sait pas exporter de gcode (%s)." % (
                    objet, type(obj).__name__)

            def _export():
                obj.export_gcode(fichier)

            BRIDGE.call(_export)
            if os.path.isfile(fichier):
                size = os.path.getsize(fichier)
                return "OK: %s ecrit (%d octets)." % (fichier, size)
            return "ERREUR: le fichier n'a pas ete cree: %s" % fichier
        except Exception as exc:  # noqa: BLE001
            return _err(exc)

    @server.tool(name="enregistrer", description=(
        "Enregistre le projet FlatCAM courant dans un fichier .fcinfo."))
    def enregistrer(chemin: str) -> str:
        try:
            app = _app()

            def _save():
                # save_project retourne None meme en cas d'echec IOError
                # (FlatCAMApp.py l.4382-4424) : verifier le fichier apres.
                app.save_project(chemin)

            BRIDGE.call(_save)
            if os.path.isfile(chemin):
                return "OK: projet enregistre: %s" % chemin
            return "ERREUR: echec de sauvegarde (fichier absent): %s" % chemin
        except Exception as exc:  # noqa: BLE001
            return _err(exc)

    @server.tool(name="fermer", description=(
        "Ferme proprement FlatCAM (quitte l'application)."))
    def fermer() -> str:
        try:
            app = _app()

            def _close():
                # singleShot : le thread daemon MCP doit pouvoir flusher la
                # reponse avant la mort de l'application.
                from PyQt5 import QtCore, QtWidgets
                QtCore.QTimer.singleShot(
                    300, QtWidgets.QApplication.instance().quit)

            BRIDGE.call(_close)
            return "OK: fermeture de FlatCAM demandee."
        except Exception as exc:  # noqa: BLE001
            return _err(exc)

    return server


# ---------------------------------------------------------------------------
# Modes serveur / client
# ---------------------------------------------------------------------------
def serve():
    """Mode serveur : Qt sur le thread principal, MCP sur un thread daemon."""
    import contextlib
    import io

    from PyQt5 import QtCore, QtWidgets

    from FlatCAMApp import App
    from mcp.server.mcpserver import MCPServer

    # Nettoyage argv (le module FlatCAMApp applique getopt au niveau module).
    sys.argv = sys.argv[:1]

    app = QtWidgets.QApplication(sys.argv)
    QtCore.QDir.setSearchPaths(
        "share", ["share", "share/flatcam", "/usr/share/flatcam"])

    app_holder = {}

    # Construction de App() : redirect_stdout pour ne pas polluer le canal
    # MCP (stdout) ; NE PAS reassigner sys.stdout avant server.run (le SDK
    # v2 duplique le fd 1).
    with contextlib.redirect_stdout(io.StringIO()):
        fc = App()
    app_holder['app'] = fc
    app_holder['qtapp'] = app

    # QTimer : draine la queue des appels MCP vers le thread Qt (1 job/tick
    # avec garde de reentrance dans le Bridge).
    timer = QtCore.QTimer()

    def drain():
        if not BRIDGE.busy:
            try:
                job = BRIDGE.q.get_nowait()
            except queue.Empty:
                return
            job()

    timer.timeout.connect(drain)
    timer.start(50)

    server = MCPServer("flatcam", version="8.5")
    build_tools(server, app_holder)

    def run_mcp():
        server.run(transport='stdio')

    t = threading.Thread(target=run_mcp, daemon=True)
    t.start()

    sys.exit(app.exec_())


def client():
    """Mode client de test : lance le serveur en sous-process, handshake,
    list_tools puis appelle quelques outils."""
    import asyncio

    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    async def run():
        # Pas de parametre env : l'environnement du parent (dont
        # QT_QPA_PLATFORM eventuel) est herite, comme dans le micro-test
        # valide client_micro.py.
        params = StdioServerParameters(
            command=sys.executable,
            args=[os.path.join(_HERE, "mcp_flatcam.py")])
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                tools = await session.list_tools()
                print("OUTILS: %d" % len(tools.tools))
                for t in tools.tools:
                    print("- %s" % t.name)
                r = await session.call_tool("statut", {})
                print("STATUT:\n%s" % r.content[0].text)
                r = await session.call_tool("list_commands", {})
                print("COMMANDS:\n%s" % r.content[0].text[:800])

    asyncio.run(run())


if __name__ == "__main__":
    if "--client" in _argv_backup:
        client()
    else:
        serve()