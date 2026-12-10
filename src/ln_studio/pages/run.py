from functools import partial
from livenodes import viewer
import os
import queue
import logging
import threading as th
from logging.handlers import QueueHandler, QueueListener
from qtpy.QtWidgets import QVBoxLayout, QLabel
from qtpy import QtCore

# from PyQtAds import QtAds
from ln_studio.qtpydocking import (DockManager, DockWidget, DockWidgetArea)
from ln_studio.qtpydocking.enums import DockWidgetFeature

import multiprocessing as mp

from livenodes import Node, Graph

from ln_studio.components.node_views import node_view_mapper
from ln_studio.components.page import Page, Action, ActionKind

# adapted from: https://stackoverflow.com/questions/39835300/python-qt-and-matplotlib-scatter-plots-with-blitting
class Run(Page):

    def __init__(self, pipeline_path, pipeline, parent=None, distributed=False):
        super().__init__(parent=parent)
        # run the graph across livenodes hosts (Graph.start_all(distributed=True)); views still draw here
        self.distributed = distributed

        if hasattr(pipeline, 'get_non_macro_node'):
            pipeline = pipeline.get_non_macro_node()

        self.pipeline = pipeline
        self.graph = Graph(start_node=pipeline)
        self.pipeline_path = pipeline_path
        self.pipeline_gui_path = pipeline_path.replace('.yml', '_gui_dock.xml')
        self.worker = None
        self.logger = logging.getLogger("LN-Studio")

        # === Setup draw canvases =================================================
        self.nodes = [n for n in Node.discover_graph(pipeline) if isinstance(n, viewer.View)]
        self.draw_widgets = list(map(partial(node_view_mapper, self), self.nodes))
        
        # QtAds.CDockManager.setConfigFlag(QtAds.CDockManager.XmlCompressionEnabled, False)
        
        self.layout = QVBoxLayout(self)
        # start failures, lost hosts and where a distributed run placed its nodes
        self.status_label = QLabel("")
        self.status_label.setWordWrap(True)
        self.status_label.setTextInteractionFlags(QtCore.Qt.TextSelectableByMouse)
        self.status_label.setVisible(False)
        self.layout.addWidget(self.status_label)
        # self.dock_manager = QtAds.CDockManager(self)
        self.dock_manager = DockManager(self)
        self.layout.addWidget(self.dock_manager, stretch=1)
        self.widgets = []

        def debug_partial(logger, *text):
            logger.debug(' '.join(map(str, text)))

        for widget, node in zip(self.draw_widgets, self.nodes):
            # dock_widget = QtAds.CDockWidget(node.name)
            # in case of macro node
            name = node.get_name_resolve_macro() if hasattr(node, "get_name_resolve_macro") else node.name
            dock_widget = DockWidget(name)
            dock_widget.set_feature(DockWidgetFeature.closable, False)
            self.widgets.append(dock_widget)
            dock_widget.view_toggled.connect(partial(debug_partial, self.logger, '=======', str(node), "qt emitted signal"))
            dock_widget.set_widget(widget)
            # dock_widget.setFeature(QtAds.CDockWidget.DockWidgetClosable, False)

            # self.dock_manager.addDockWidget(QtAds.RightDockWidgetArea, dock_widget)
            self.dock_manager.add_dock_widget(DockWidgetArea.right, dock_widget)

        if os.path.exists(self.pipeline_gui_path):
            with open(self.pipeline_gui_path, 'r') as f:
                self.dock_manager.restore_state(QtCore.QByteArray(f.read().encode()))

        # restore might remove some of the newly added widgets -> add it back in here
        for widget, node in zip(self.widgets, self.nodes):
            if widget.is_closed():
                # print('----', str(node))
                widget.set_closed_state(False)
                # self.dock_manager.addDockWidget(QtAds.RightDockWidgetArea, widget)
                self.dock_manager.add_dock_widget(DockWidgetArea.right, widget)


        # === Start pipeline =================================================
        self.worker_term_lock = mp.Lock()
        self.worker_stopped_lock = mp.Lock()
        self._start_pipeline()

    # --- status line (filled by the worker process through a queue) -------------------------------
    def _init_status(self):
        if getattr(self, 'status_queue', None) is not None:
            return
        self.status_queue = mp.Queue()
        self.status_timer = QtCore.QTimer(self)
        self.status_timer.timeout.connect(self._poll_status)
        self.status_timer.start(200)

    def _poll_status(self):
        while True:
            try:
                msg = self.status_queue.get_nowait()
            except (queue.Empty, OSError, ValueError):
                return
            self._show_status(msg)

    def _show_status(self, msg):
        label = getattr(self, 'status_label', None)
        if label is not None:
            label.setText(msg)
            label.setToolTip(msg)
            label.setVisible(bool(msg))

    def _start_pipeline(self):
        if self.worker is None:
            self.worker_term_lock.acquire()
            self._init_status()

            parent_log_queue = mp.Queue()
            logger_name = 'LN-Studio'
            
            # self.worker_log_handler_termi_sig = th.Event()

            # self.worker_log_handler = th.Thread(target=drain_log_queue, args=(parent_log_queue, logger_name, self.worker_log_handler_termi_sig))
            # self.worker_log_handler.deamon = True
            # self.worker_log_handler.name = f"LogDrain-{self.worker_log_handler.name.split('-')[-1]}"
            # self.worker_log_handler.start()
            # the worker's records go to this process's handlers (each applies its own level)
            self.queue_listener = QueueListener(parent_log_queue, *logging.getLogger().handlers,
                                                respect_handler_level=True)
            self.queue_listener.start()

            self.worker = mp.Process(target=self.worker_start, args=(parent_log_queue, logger_name, self.status_queue),
                                     name="LN-Executor")
            # self.worker.daemon = True # not possible since the node graph might create it's own threads and processes
            self.worker.start()

    def worker_start(self, subprocess_log_queue, logger_name, status_queue=None):
        logger = logging.getLogger(logger_name)
        logger.addHandler(QueueHandler(subprocess_log_queue))
        logger.propagate = False

        summary = []  # the placement line stays visible, later news is appended to it

        def status(msg, keep_summary=True):
            if status_queue is not None:
                status_queue.put(' '.join(summary + ([msg] if msg else [])) if keep_summary else msg)

        logger.info(f"Starting Worker")
        self.worker_stopped_lock.acquire()
        try:
            try:
                if getattr(self, 'distributed', False):
                    if not supports_distributed(self.graph):
                        raise RuntimeError("Distributed runs need a livenodes version with distributed hosts "
                                           "(pip install -U 'livenodes')")
                    self.graph.start_all(distributed=True)
                    placement = getattr(self.graph, 'placement', {}) or {}
                    logger.info(f"Placement: {placement}")
                    summary.append(placement_summary(placement) + '.')
                    status('')
                else:
                    # explicit: start_all() would follow LIVENODES_DISTRIBUTED, Debug and local runs stay local
                    # (older livenodes releases have no distributed option and always run locally)
                    self.graph.start_all(**({'distributed': False} if supports_distributed(self.graph) else {}))
            except Exception as err:
                # e.g. no host can run a node, or a pinned host is not reachable: stay on this page until
                # the user goes back (instead of leaving the stop handshake waiting forever)
                logger.exception("Could not start the pipeline")
                status(f"Start failed: {err}", keep_summary=False)
                self.worker_term_lock.acquire()
                self.worker_term_lock.release()
                return

            reported = False
            while not self.worker_term_lock.acquire(timeout=1, block=True):
                errors = getattr(self.graph, 'errors', [])
                if (errors or self.graph.is_finished()) and not reported:
                    reported = True
                    if errors:
                        # e.g. a host was lost
                        logger.error(f"Pipeline failed: {'; '.join(errors)}")
                        status(f"Failed: {'; '.join(errors)}")
                    else:
                        status("Finished: go back to return to the home screen.")
                    logger.info(f"Worker finished. Waiting for user to return to home screen.")

            self.worker_term_lock.release()
            logger.info(f"Stopping Worker")
            # timeout to make sure potential non-returning nodes do not block until eternity
            self.graph.stop_all()
        finally:
            self.worker_stopped_lock.release()
        logger.info(f"Worker Stopped")

    def stop(self, *args, **kwargs):
        self.logger.info('Stopping pipeline')
        self._stop_pipeline()

    # i would have assumed __del__ would be the better fit, but that doesn't seem to be called when using del... for some reason
    # will be called in parent view, but also called on exiting the canvas
    def _stop_pipeline(self):
        self.logger.info(f"Stopping Widgets")
        if self.worker is not None:
            # Tell the process to terminate, then wait until it returns
            self.worker_term_lock.release()
            
            self.logger.info(f"Stopping Worker")
            # Block until graph finished all it's nodes
            self.worker_stopped_lock.acquire()
            self.worker_stopped_lock.release()
            self.logger.info('View terminated')

            self.logger.info('Terminating draw widgets')
            # let the worker exit by itself first: killing it while it writes a log record (it still logs after
            # releasing the lock) leaves a half record in the log queue, and the listener would wait on it forever
            self.worker.join(timeout=5)
            if self.worker.is_alive():
                self.logger.info(f"Killing Worker")
                self.worker.terminate()
                self.worker.join(timeout=2)

            # self.worker_log_handler_termi_sig.set()
            self.worker = None

        for widget in self.draw_widgets:
            widget.stop()

        if getattr(self, "queue_listener", None) is not None:
            listener, self.queue_listener = self.queue_listener, None
            # QueueListener.stop() joins without a timeout: bound it in case a killed worker left a partial record
            listener.enqueue_sentinel()
            thread = getattr(listener, '_thread', None)
            if thread is not None:
                thread.join(timeout=2)
            listener._thread = None
        if getattr(self, 'status_timer', None) is not None:
            # last news from the worker, then release the timer and the queue (the page is not deleted on Back)
            self._poll_status()
            self.status_timer.stop()
            self.status_timer = None
            self.status_queue.cancel_join_thread()
            self.status_queue.close()
            self.status_queue = None
           

    def get_actions(self):
        return [ \
            Action(label="Back", fn=self.save, kind=ActionKind.BACK),
            # Action(label="Cancel", kind=ActionKind.BACK),
        ]

    def save(self):
        with open(self.pipeline_gui_path, 'w') as f:
            f.write(self.dock_manager.save_state().data().decode())


def supports_distributed(graph):
    """Whether the installed livenodes can run graphs across hosts (Graph.start_all(distributed=...))."""
    import inspect
    try:
        return 'distributed' in inspect.signature(graph.start_all).parameters
    except (TypeError, ValueError):
        return False


def placement_summary(placement):
    """One line for the status label: where a distributed run placed its nodes."""
    remote = {}
    local = 0
    for host in placement.values():
        if host == 'local':
            local += 1
        else:
            remote[host] = remote.get(host, 0) + 1
    if not remote:
        return "No remote hosts found: running locally"
    hosts = ', '.join(f"{host} ({n})" for host, n in sorted(remote.items()))
    n = sum(remote.values())
    return f"Distributed: {n} node{'s' if n != 1 else ''} on {hosts}, {local} here"
