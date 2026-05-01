package us.chato.teleflix

import android.os.Bundle
import com.getcapacitor.BridgeActivity

class MainActivity : BridgeActivity() {
    override fun onCreate(savedInstanceState: Bundle?) {
        // Register custom plugins BEFORE super.onCreate so the bridge picks
        // them up when it instantiates the WebView. See:
        // https://capacitorjs.com/docs/plugins/android
        registerPlugin(IptvPlayerPlugin::class.java)
        registerPlugin(RemoteCursorPlugin::class.java)
        super.onCreate(savedInstanceState)
    }
}
