"""Mobisochrone Android : lance server.py en arrière-plan et affiche la page dans une WebView plein écran."""
import os
import threading

from kivy.app import App
from kivy.clock import Clock
from kivy.core.window import Window
from kivy.uix.label import Label

PORT = 8000


class Mobi(App):
    def build(self):
        # doit être défini AVANT l'import de server (chemin du fichier d'horaires, dans le stockage de l'appli)
        os.environ["HORAIRES"] = os.path.join(self.user_data_dir, "horaires.bin")
        try:
            import certifi
            os.environ["SSL_CERT_FILE"] = certifi.where()
        except Exception:  # noqa: BLE001
            pass
        self.msg = Label(text="Démarrage…", halign="center")
        Clock.schedule_once(self.start, 0.3)
        Window.bind(on_keyboard=self.on_key)
        self.wv = None
        return self.msg

    def start(self, _dt):
        try:
            import server
            server.ensure_timetable()
            from http.server import ThreadingHTTPServer
            httpd = ThreadingHTTPServer(("127.0.0.1", PORT), server.Handler)
            threading.Thread(target=httpd.serve_forever, daemon=True).start()
            self.open_webview()
        except Exception as e:  # noqa: BLE001
            import traceback
            self.msg.text = "Erreur : " + str(e) + "\n" + traceback.format_exc()[-600:]

    def open_webview(self):
        from android.runnable import run_on_ui_thread
        from jnius import autoclass

        @run_on_ui_thread
        def create():
            WebView = autoclass("android.webkit.WebView")
            WebViewClient = autoclass("android.webkit.WebViewClient")
            LayoutParams = autoclass("android.view.ViewGroup$LayoutParams")
            activity = autoclass("org.kivy.android.PythonActivity").mActivity
            wv = WebView(activity)
            st = wv.getSettings()
            st.setJavaScriptEnabled(True)
            st.setDomStorageEnabled(True)
            st.setGeolocationEnabled(True)
            wv.setWebViewClient(WebViewClient())
            activity.addContentView(wv, LayoutParams(-1, -1))
            wv.loadUrl(f"http://127.0.0.1:{PORT}/")
            self.wv = wv

        create()

    def on_key(self, window, key, *args):
        if key == 27 and self.wv is not None:   # bouton Retour : page précédente
            from android.runnable import run_on_ui_thread

            @run_on_ui_thread
            def back():
                if self.wv.canGoBack():
                    self.wv.goBack()
            back()
            return True
        return False


if __name__ == "__main__":
    Mobi().run()
