package jp.tatata.digamobile

import android.Manifest
import android.animation.ObjectAnimator
import android.animation.ValueAnimator
import android.app.Activity
import android.app.AlertDialog
import android.app.PendingIntent
import android.content.Context
import android.content.ContentResolver
import android.content.Intent
import android.content.pm.PackageInstaller
import android.content.pm.PackageManager
import android.content.res.ColorStateList
import android.graphics.Typeface
import android.graphics.drawable.ColorDrawable
import android.graphics.drawable.GradientDrawable
import android.graphics.drawable.RippleDrawable
import android.net.ConnectivityManager
import android.net.Uri
import android.net.wifi.WifiManager
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.os.PowerManager
import android.provider.DocumentsContract
import android.text.InputType
import android.view.Gravity
import android.view.View
import android.view.ViewGroup
import android.view.inputmethod.InputMethodManager
import android.view.WindowManager
import android.widget.*
import androidx.viewpager.widget.PagerAdapter
import androidx.viewpager.widget.ViewPager
import com.chaquo.python.Python
import com.google.mlkit.vision.barcode.common.Barcode
import com.google.mlkit.vision.codescanner.GmsBarcodeScannerOptions
import com.google.mlkit.vision.codescanner.GmsBarcodeScanning
import com.chaquo.python.android.AndroidPlatform
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.net.HttpURLConnection
import java.net.URL
import java.util.concurrent.Executors
import java.util.concurrent.atomic.AtomicBoolean

/**
 * 選んだ保存先フォルダ(本体のフォルダ・SDカード・外付けHDDなど)の中のファイル操作。
 * こうした場所はパスでは開けないので、Android標準の仕組み(フォルダ選択で得た許可)を通して扱う。
 */
object Saf {
    private const val PLAIN = "application/octet-stream"   // この種類で作ると、指定した名前がそのまま使われる

    private fun rootDoc(tree: Uri): Uri = DocumentsContract.buildDocumentUriUsingTree(tree, DocumentsContract.getTreeDocumentId(tree))

    fun label(tree: Uri): String = try {
        val id = DocumentsContract.getTreeDocumentId(tree)
        val volume = id.substringBefore(':'); val path = id.substringAfter(':', "")
        (if (volume == "primary") "本体" else "外部ストレージ（$volume）") + " / " + path.ifBlank { "いちばん上" }
    } catch (_: Throwable) { tree.toString() }

    fun create(resolver: ContentResolver, tree: Uri, name: String): Uri =
        DocumentsContract.createDocument(resolver, rootDoc(tree), PLAIN, name) ?: throw IllegalStateException("保存先フォルダにファイルを作れません")

    /** ファイルを開いて、Python側へ渡せる番号(ファイル記述子)を返す。閉じるのは受け取った側。 */
    fun fd(resolver: ContentResolver, uri: Uri, mode: String): Int =
        resolver.openFileDescriptor(uri, mode)?.detachFd() ?: throw IllegalStateException("保存先のファイルを開けません")

    fun rename(resolver: ContentResolver, uri: Uri, name: String): Uri = DocumentsContract.renameDocument(resolver, uri, name) ?: uri

    fun delete(resolver: ContentResolver, uri: Uri): Boolean = try { DocumentsContract.deleteDocument(resolver, uri) } catch (_: Throwable) { false }

    fun writeText(resolver: ContentResolver, tree: Uri, name: String, text: String): Uri {
        val uri = create(resolver, tree, name)
        resolver.openOutputStream(uri, "w")!!.use { it.write(text.toByteArray(Charsets.UTF_8)) }
        return uri
    }

    fun readText(resolver: ContentResolver, uri: Uri): String = try {
        val buffer = ByteArray(256 * 1024); var n = 0
        resolver.openInputStream(uri)!!.use { input ->
            while (n < buffer.size) { val r = input.read(buffer, n, buffer.size - n); if (r < 0) break; n += r }
        }
        String(buffer, 0, n, Charsets.UTF_8)
    } catch (_: Throwable) { "" }

    /** フォルダ直下のファイル一覧。項目は name / size / modified / uri。 */
    fun list(resolver: ContentResolver, tree: Uri): List<JSONObject> {
        val result = ArrayList<JSONObject>()
        val children = DocumentsContract.buildChildDocumentsUriUsingTree(tree, DocumentsContract.getTreeDocumentId(tree))
        val columns = arrayOf(DocumentsContract.Document.COLUMN_DOCUMENT_ID, DocumentsContract.Document.COLUMN_DISPLAY_NAME,
            DocumentsContract.Document.COLUMN_SIZE, DocumentsContract.Document.COLUMN_LAST_MODIFIED, DocumentsContract.Document.COLUMN_MIME_TYPE)
        val cursor = resolver.query(children, columns, null, null, null) ?: throw IllegalStateException("保存先フォルダを読めません")
        cursor.use { c ->
            while (c.moveToNext()) {
                if (c.getString(4) == DocumentsContract.Document.MIME_TYPE_DIR) continue
                result.add(JSONObject().put("name", c.getString(1) ?: "").put("size", if (c.isNull(2)) 0L else c.getLong(2))
                    .put("modified", if (c.isNull(3)) 0L else c.getLong(3))
                    .put("uri", DocumentsContract.buildDocumentUriUsingTree(tree, c.getString(0)).toString()))
            }
        }
        return result
    }
}

/**
 * 取得・送信の進行状態。画面(Activity)が作り直されても失われないよう、アプリ全体で1つだけ持つ。
 * queue などの中身は必ずメインスレッドで触る。
 */
object TransferState {
    val active = AtomicBoolean(false)
    val cancelRequested = AtomicBoolean(false)
    val worker = Executors.newSingleThreadExecutor()      // 取得・送信(長時間)用
    val quick = Executors.newSingleThreadExecutor()       // 一覧取得など短い処理用
    val io = Executors.newSingleThreadExecutor()          // 更新のダウンロードやファイル書き出し用(一覧取得を待たせない)
    val main = Handler(Looper.getMainLooper())
    val queue = ArrayList<JSONObject>()
    var queueRestored = false      // 保存リストを、前回のぶんから読み戻したか(アプリを起動してから1回だけ読む)
    var label = "受信"
    var upload = false
    var headline = ""
    var progressText = ""
    var progressPercent = -1
    var summary: String? = null
    var details: String? = null
    var current: MainActivity? = null
    var wakeLock: PowerManager.WakeLock? = null
    var wifiLock: WifiManager.WifiLock? = null
    private var poll: Runnable? = null

    /** 保存リストをファイルに残す(アプリを閉じても・アップデートしても、失敗や待機中が消えないように)。メインスレッドで呼ぶ。 */
    fun persistQueue(dir: File) {
        if (!queueRestored) return      // 読み戻す前に、空のリストで上書きしない
        try {
            val list = JSONArray(); queue.forEach { list.put(it) }
            val tmp = File(dir, "queue.json.tmp")
            tmp.writeText(list.toString())
            tmp.renameTo(File(dir, "queue.json"))
        } catch (_: Throwable) {}
    }

    /** 前回の保存リストを読み戻す。取得の途中だったものは「待機中」に戻す。メインスレッドで呼ぶ。 */
    fun restoreQueue(dir: File) {
        if (queueRestored) return
        queueRestored = true
        if (queue.isNotEmpty() || active.get()) return
        try {
            val list = JSONArray(File(dir, "queue.json").readText())
            for (i in 0 until list.length()) {
                val item = list.getJSONObject(i)
                item.remove("skip")
                if (item.optString("state") == "run") item.put("state", "wait").put("message", "前回は途中で止まりました")
                queue.add(item)
            }
        } catch (_: Throwable) {}
    }

    fun formatSize(bytes: Long): String = when {
        bytes <= 0 -> "サイズ不明"
        bytes >= 1024L * 1024 * 1024 -> String.format("%.2f GB", bytes / (1024.0 * 1024 * 1024))
        else -> String.format("%.0f MB", bytes / (1024.0 * 1024))
    }

    fun begin(app: Context, dataDir: File, label: String, upload: Boolean, headline: String) {
        active.set(true); cancelRequested.set(false)
        this.label = label; this.upload = upload; this.headline = headline
        progressText = "準備しています…"; progressPercent = -1; summary = null; details = null
        try {
            val pm = app.getSystemService(Context.POWER_SERVICE) as PowerManager
            wakeLock = pm.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "DigaMobile:transfer").apply { acquire(12 * 60 * 60 * 1000L) }
            val wm = app.getSystemService(Context.WIFI_SERVICE) as WifiManager
            wifiLock = wm.createWifiLock(WifiManager.WIFI_MODE_FULL_HIGH_PERF, "DigaMobile:transfer").apply { setReferenceCounted(false); acquire() }
        } catch (_: Throwable) {}
        try { File(dataDir, "transfer_progress.json").delete() } catch (_: Throwable) {}
        try {
            app.startForegroundService(Intent(app, TransferService::class.java).putExtra("title", headline).putExtra("upload", upload))
        } catch (_: Throwable) {}
        val runnable = object : Runnable {
            override fun run() {
                if (!active.get()) return
                try {
                    val f = File(dataDir, "transfer_progress.json")
                    if (f.isFile) {
                        val p = JSONObject(f.readText())
                        val written = p.optLong("written"); val total = p.optLong("total"); val sent = p.optLong("sent", -1)
                        val receiving = !(total > 0 && written >= total && sent >= 0)
                        if (p.optBoolean("done")) { progressText = "仕上げをしています…"; progressPercent = 100 }
                        else if (p.optBoolean("checking")) {
                            progressPercent = -1
                            progressText = "受け取りは終わりました。PCのファイルと内容を照らし合わせています…"
                        }
                        else if (receiving && this@TransferState.upload && total > 0 && written >= total) {
                            // 送り終わったあと、PCが録画を読み直して照合している間(数分かかることがある)
                            progressPercent = -1
                            progressText = "送信は終わりました。PC側で内容を確認しています…（数分かかることがあります）"
                        }
                        else if (receiving) {
                            progressPercent = if (total > 0) (written * 100 / total).toInt().coerceIn(0, 100) else -1
                            progressText = "${this@TransferState.label}中 ${formatSize(written)}" +
                                (if (total > 0) " / ${formatSize(total)}（${progressPercent}%）" else "") +
                                (if (sent >= 0) " ・ PC送信済み ${if (sent == 0L) "0 MB" else formatSize(sent)}" else "")
                        } else if (sent >= total) {
                            progressPercent = -1
                            progressText = "送信は終わりました。PC側で内容を確認しています…（数分かかることがあります）"
                        } else {
                            progressPercent = (sent * 100 / total).toInt().coerceIn(0, 100)
                            progressText = "受信完了。残りをPCへ送信中 ${formatSize(sent)} / ${formatSize(total)}（${progressPercent}%）"
                        }
                    }
                } catch (_: Throwable) {}
                Notifier.update(app, this@TransferState.headline, progressText, progressPercent, this@TransferState.upload)
                current?.showProgress()
                main.postDelayed(this, 1000)
            }
        }
        poll = runnable
        main.postDelayed(runnable, 500)
    }

    /** メインスレッドで呼ぶ。 */
    fun end(app: Context, title: String, summaryText: String, detailText: String?) {
        active.set(false)
        poll?.let { main.removeCallbacks(it) }; poll = null
        try { wakeLock?.release() } catch (_: Throwable) {}
        try { wifiLock?.release() } catch (_: Throwable) {}
        wakeLock = null; wifiLock = null
        try { app.stopService(Intent(app, TransferService::class.java)) } catch (_: Throwable) {}
        summary = summaryText; details = detailText
        Notifier.finished(app, title, summaryText)
        current?.onTransferFinished()
    }
}

class MainActivity : Activity() {
    private val main = TransferState.main
    private lateinit var status: TextView
    private lateinit var progressBar: ProgressBar
    private lateinit var cancelButton: Button
    private lateinit var content: LinearLayout          // いま描いている画面の中身(描くときだけ切り替わる)
    private lateinit var pager: ViewPager
    private val pages = LinkedHashMap<String, LinearLayout>()
    private var renderingKey = "rec"
    private var savedLoaded = false
    private lateinit var actionBar: LinearLayout
    private lateinit var dataDir: File
    private lateinit var recordingsDir: File
    private lateinit var python: Python
    private val tabViews = LinkedHashMap<String, TextView>()
    private var tab = "rec"
    private var servers = JSONArray()
    /** レコーダーの中を見て回るためのタブ1枚ぶん。フォルダを長押しすると増える。 */
    private class BrowseTab(val server: JSONObject) {
        val viaPc = server.optBoolean("via_pc")     // 自宅PCに代わりに見てもらうレコーダー(外出先から使う)
        var folder = "0"
        var folderTitle = ""
        val parents = ArrayList<Pair<String, String>>()   // 上の階層の (ID, 名前)
        var entries = JSONArray()
        var loading = false
        fun title(): String = if (folder == "0" || folderTitle.isBlank()) server.optString("name") else folderTitle
    }
    private val browseTabs = ArrayList<BrowseTab>()
    private var browseIndex = -1            // -1 はレコーダーを選ぶ画面
    private var tabStrip: View? = null
    private var sortMode = 0
    private var lastBackPress = 0L
    private val tabOrder = listOf("rec", "queue", "saved", "settings")
    private val sortTitles = listOf("レコーダーの順", "日付が新しい順", "日付が古い順", "タイトル順", "サイズが大きい順", "時間が長い順")
    private val selected = LinkedHashMap<String, JSONObject>()
    private var fetchedKeys = HashSet<String>()      // 取得済みの録画の目印(「録画のID|タイトル」)
    private var pcKeys = HashSet<String>()           // PCの保存先フォルダにすでにある録画の目印(同じ形)
    private var savedRows = JSONArray()
    private var sentRows = JSONArray()
    private var pendingExport: File? = null
    private var writeSidecar = true
    private var saveMode = 0
    private var deleteAfterSend = false
    private var idleStatus = ""
    private var multicastLock: WifiManager.MulticastLock? = null
    private var updateInfo: JSONObject? = null
    private var updateMessage = ""
    private val updateApi = "https://api.github.com/repos/tatata17/Rokuga-Bin/releases/latest"
    private val installAction = "jp.tatata.digamobile.INSTALL_STATUS"
    private var queueEditing = false                    // 保存リストの「消すモード」(長押しで入る)
    private var pcJob: JSONObject? = null               // 自宅PCが進めている取得の様子(最後に聞いた時点)
    private var pcJobText = ""
    private var pcPolling = false
    private val pcNoted = HashSet<String>()
    private val pullResults = HashMap<String, String>()   // 自宅PCから受け取れなかった録画 → 理由(この画面を開いている間だけ)

    /** 自宅PCからスマホに受け取り済みの録画(PC側のファイル名)。アップデートしても残す。 */
    private fun pulledNames(): Set<String> = prefs().getStringSet("pulled_names", emptySet()) ?: emptySet()
    private fun markPulled(name: String) {
        val names = HashSet(pulledNames()); names.add(name)
        prefs().edit().putStringSet("pulled_names", names).apply()
    }
    private val safDocs = HashMap<String, String>()     // 保存先フォルダの「ファイル名 → 場所」(最後に一覧を読んだ時点)
    private var lastListing = ""
    private var treeProblem = ""
    private val OPEN_TREE = 503
    private val CREATE_EXPORT = 501
    private val OPEN_CREDENTIALS = 502

    private val cPrimary = 0xFF1B5E9B.toInt()
    private val cBackground = 0xFFF2F4F7.toInt()
    private val cCard = 0xFFFFFFFF.toInt()
    private val cText = 0xFF1C2127.toInt()
    private val cSub = 0xFF5E6978.toInt()
    private val cLine = 0xFFDDE2E8.toInt()
    private val cGood = 0xFF2E7D32.toInt()
    private val cBad = 0xFFC62828.toInt()
    private val cWarn = 0xFF9A6200.toInt()

    private val saveModeTitles = listOf("スマホに保存する", "保存しながらPCへ送る", "保存せずPCへ直接送る")
    private val saveModeNotes = listOf(
        "取得した録画をスマホの中に置きます。あとからPCへ送れます。",
        "スマホに書き込みながら、書けた分からPCへ送ります。",
        "スマホの空き容量を使いません。回線が遅いと取得も遅くなります。"
    )

    // ---------------------------------------------------------------- 起動

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        dataDir = File(filesDir, "diga").apply { mkdirs() }
        recordingsDir = File(getExternalFilesDir(null) ?: filesDir, "recordings").apply { mkdirs() }
        val wm = applicationContext.getSystemService(WIFI_SERVICE) as WifiManager
        multicastLock = wm.createMulticastLock("diga-ssdp").apply { setReferenceCounted(false); acquire() }
        if (!Python.isStarted()) Python.start(AndroidPlatform(this))
        python = Python.getInstance()
        val prefs = prefs()
        saveMode = prefs.getInt("save_mode", 0).coerceIn(0, 2)
        deleteAfterSend = prefs.getBoolean("delete_after_send", false)
        writeSidecar = prefs.getBoolean("write_sidecar", true)
        sortMode = prefs.getInt("sort_mode", 0).coerceIn(0, sortTitles.size - 1)
        TransferState.current = this
        TransferState.restoreQueue(dataDir)
        buildUi()
        loadFetchedKeys(); loadPcKeys()
        if (Build.VERSION.SDK_INT >= 33 && checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED) {
            requestPermissions(arrayOf(Manifest.permission.POST_NOTIFICATIONS), 601)
        }
        if (TransferState.active.get()) {
            window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
            showProgress(); showTab("queue")
            tabOrder.filter { it != tab }.forEach { renderPage(it) }
        } else {
            showTab("rec")
            tabOrder.filter { it != tab }.forEach { renderPage(it) }
            startPcPolling()
            runPython("self_test", dataDir.absolutePath) { raw ->
                val r = JSONObject(raw)
                if (!r.optBoolean("ok")) showError(r)
                else setStatus(TransferState.summary ?: if (hasCredentials()) "準備完了。レコーダーを検索してください。" else "最初に「設定」で鍵（credentials.env）を読み込んでください。")
            }
        }
    }

    override fun onStop() {
        TransferState.persistQueue(dataDir)
        super.onStop()
    }

    override fun onDestroy() {
        if (TransferState.current === this) TransferState.current = null
        try { multicastLock?.release() } catch (_: Throwable) {}
        super.onDestroy()
    }

    private fun prefs() = getSharedPreferences("pc_send", MODE_PRIVATE)
    /** 設定で選んだ保存先フォルダ。選んでいなければ null(アプリ内に保存)。 */
    private fun treeUri(): Uri? = prefs().getString("tree_uri", null)?.takeIf { it.isNotBlank() }?.let { Uri.parse(it) }
    private fun hasCredentials() = File(dataDir, "pydtcpip/credentials.env").isFile
    private fun dp(v: Int): Int = (v * resources.displayMetrics.density + 0.5f).toInt()
    private fun formatSize(bytes: Long) = TransferState.formatSize(bytes)

    // ---------------------------------------------------------------- 部品

    private fun rounded(color: Int, radius: Int, stroke: Int = 0): GradientDrawable = GradientDrawable().apply {
        setColor(color); cornerRadius = dp(radius).toFloat()
        if (stroke != 0) setStroke(dp(1), stroke)
    }

    private fun styledButton(label: String, filled: Boolean, action: () -> Unit): Button = Button(this).apply {
        text = label; isAllCaps = false; textSize = 14f; stateListAnimator = null
        minHeight = dp(44); minimumHeight = dp(44); setPadding(dp(14), dp(8), dp(14), dp(8))
        setTextColor(if (filled) 0xFFFFFFFF.toInt() else cPrimary)
        val shape = if (filled) rounded(cPrimary, 8) else rounded(cCard, 8, cPrimary)
        background = RippleDrawable(ColorStateList.valueOf(0x33000000), shape, null)
        setOnClickListener { action() }
    }

    private fun primaryButton(label: String, action: () -> Unit) = styledButton(label, true, action)
    private fun secondaryButton(label: String, action: () -> Unit) = styledButton(label, false, action)

    private fun setEnabledLook(button: Button, enabled: Boolean) { button.isEnabled = enabled; button.alpha = if (enabled) 1f else 0.45f }

    private fun label(text: String, size: Float = 14f, color: Int = cText, bold: Boolean = false): TextView = TextView(this).apply {
        this.text = text; textSize = size; setTextColor(color)
        if (bold) setTypeface(typeface, Typeface.BOLD)
    }

    private fun card(): LinearLayout = LinearLayout(this).apply {
        orientation = LinearLayout.VERTICAL; background = rounded(cCard, 10, cLine)
        setPadding(dp(14), dp(12), dp(14), dp(12))
    }

    private fun addBlock(view: View, top: Int = 10) {
        content.addView(view, LinearLayout.LayoutParams(-1, -2).apply { topMargin = dp(top) })
    }

    private fun heading(text: String) { addBlock(label(text, 17f, cText, true), 14) }

    private fun note(text: String) { addBlock(label(text, 13f, cSub), 6) }

    private fun chip(text: String, color: Int): TextView = TextView(this).apply {
        this.text = text; textSize = 12f; setTextColor(color); setTypeface(typeface, Typeface.BOLD)
        background = rounded((color and 0x00FFFFFF) or 0x1F000000, 12)
        setPadding(dp(10), dp(3), dp(10), dp(3))
    }

    private fun buttonRow(vararg buttons: Button): LinearLayout = LinearLayout(this).apply {
        orientation = LinearLayout.HORIZONTAL
        buttons.forEachIndexed { i, b ->
            addView(b, LinearLayout.LayoutParams(0, -2, 1f).apply { if (i > 0) leftMargin = dp(8) })
        }
    }

    // ---------------------------------------------------------------- 画面の骨組み

    private fun buildUi() {
        window.statusBarColor = cPrimary
        val root = LinearLayout(this).apply { orientation = LinearLayout.VERTICAL; setBackgroundColor(cBackground) }

        val header = LinearLayout(this).apply { orientation = LinearLayout.VERTICAL; setBackgroundColor(cPrimary); setPadding(dp(16), dp(12), dp(16), dp(12)) }
        header.addView(label("録画便", 20f, 0xFFFFFFFF.toInt(), true))
        root.addView(header)

        val statusCard = LinearLayout(this).apply { orientation = LinearLayout.VERTICAL; setBackgroundColor(cCard); setPadding(dp(16), dp(10), dp(16), dp(10)) }
        val statusRow = LinearLayout(this).apply { orientation = LinearLayout.HORIZONTAL; gravity = Gravity.CENTER_VERTICAL }
        status = label("起動中…", 14f, cText)
        cancelButton = secondaryButton("中断") { cancelTransfer() }.apply { visibility = View.GONE }
        statusRow.addView(status, LinearLayout.LayoutParams(0, -2, 1f))
        statusRow.addView(cancelButton, LinearLayout.LayoutParams(-2, -2).apply { leftMargin = dp(8) })
        progressBar = ProgressBar(this, null, android.R.attr.progressBarStyleHorizontal).apply {
            max = 100; visibility = View.GONE; progressTintList = ColorStateList.valueOf(cPrimary)
        }
        statusCard.addView(statusRow)
        statusCard.addView(progressBar, LinearLayout.LayoutParams(-1, -2).apply { topMargin = dp(6) })
        root.addView(statusCard)
        root.addView(View(this).apply { setBackgroundColor(cLine) }, LinearLayout.LayoutParams(-1, dp(1)))

        // 4つの画面を横に並べ、指の動きに合わせて左右にずらして切り替える
        val pageViews = ArrayList<View>()
        for (key in tabOrder) {
            val box = LinearLayout(this).apply { orientation = LinearLayout.VERTICAL; setPadding(dp(14), dp(2), dp(14), dp(16)) }
            pages[key] = box
            pageViews.add(ScrollView(this).apply { addView(box) })
        }
        content = pages.getValue("rec")
        pager = ViewPager(this).apply {
            offscreenPageLimit = tabOrder.size      // 隣の画面も作ったままにして、ずらしている途中でも中身が見えるようにする
            adapter = object : PagerAdapter() {
                override fun getCount(): Int = pageViews.size
                override fun isViewFromObject(view: View, obj: Any): Boolean = view === obj
                override fun instantiateItem(container: ViewGroup, position: Int): Any {
                    val v = pageViews[position]
                    (v.parent as? ViewGroup)?.removeView(v)
                    container.addView(v)
                    return v
                }
                override fun destroyItem(container: ViewGroup, position: Int, obj: Any) { container.removeView(obj as View) }
            }
            addOnPageChangeListener(object : ViewPager.SimpleOnPageChangeListener() {
                override fun onPageSelected(position: Int) {
                    val key = tabOrder[position]
                    if (key != tab) {   // 指でずらして切り替えたとき
                        (getSystemService(INPUT_METHOD_SERVICE) as InputMethodManager).hideSoftInputFromWindow(windowToken, 0)
                        tab = key; updateTabs(); renderPage(key)
                    }
                }
            })
        }
        root.addView(pager, LinearLayout.LayoutParams(-1, 0, 1f))

        actionBar = LinearLayout(this).apply { orientation = LinearLayout.VERTICAL; setBackgroundColor(cCard); setPadding(dp(14), dp(8), dp(14), dp(8)); visibility = View.GONE }
        root.addView(actionBar)

        root.addView(View(this).apply { setBackgroundColor(cLine) }, LinearLayout.LayoutParams(-1, dp(1)))
        val tabs = LinearLayout(this).apply { orientation = LinearLayout.HORIZONTAL; setBackgroundColor(cCard) }
        for ((key, name) in listOf("rec" to "レコーダー", "queue" to "保存リスト", "saved" to "保存済み", "settings" to "設定")) {
            val t = TextView(this).apply {
                text = name; textSize = 13f; gravity = Gravity.CENTER; setPadding(0, dp(14), 0, dp(14))
                background = RippleDrawable(ColorStateList.valueOf(0x22000000), ColorDrawable(cCard), null)
                setOnClickListener { showTab(key) }
            }
            tabViews[key] = t
            tabs.addView(t, LinearLayout.LayoutParams(0, -2, 1f))
        }
        root.addView(tabs)
        setContentView(root)
    }

    private fun updateTabs() {
        val waiting = TransferState.queue.count { it.optString("state", "wait") != "done" }
        for ((key, view) in tabViews) {
            val on = key == tab
            view.setTextColor(if (on) cPrimary else cSub)
            view.setTypeface(null, if (on) Typeface.BOLD else Typeface.NORMAL)
            if (key == "queue") view.text = if (waiting > 0) "保存リスト ($waiting)" else "保存リスト"
        }
    }

    /** その画面へ移って、中身を描き直す。 */
    private fun showTab(key: String) {
        tab = key
        updateTabs()
        val index = tabOrder.indexOf(key)
        if (pager.currentItem != index) pager.setCurrentItem(index, true)
        renderPage(key)
    }

    /** 画面を1枚描き直す。表示中でない画面(隣の画面)も描ける。 */
    private fun renderPage(key: String) {
        content = pages.getValue(key); renderingKey = key
        if (key == tab) { actionBar.removeAllViews(); actionBar.visibility = View.GONE }
        content.removeAllViews()
        when (key) {
            "rec" -> renderRecorder()
            "queue" -> renderQueue()
            "saved" -> loadSaved()
            else -> renderSettings()
        }
        content = pages.getValue(tab); renderingKey = tab
    }

    private fun setAction(button: Button?) {
        if (renderingKey != tab) return     // 下のボタンは、表示中の画面のものだけ出す
        actionBar.removeAllViews()
        if (button == null) { actionBar.visibility = View.GONE; return }
        actionBar.addView(button, LinearLayout.LayoutParams(-1, -2))
        actionBar.visibility = View.VISIBLE
    }

    private fun setStatus(message: String) {
        runOnUiThread {
            idleStatus = message
            if (!TransferState.active.get()) status.text = message
        }
    }

    /** 取得・送信中の表示を更新する(TransferState から1秒ごとに呼ばれる)。 */
    fun showProgress() {
        if (!TransferState.active.get()) return
        status.text = "${TransferState.headline}\n${TransferState.progressText}"
        progressBar.visibility = View.VISIBLE
        progressBar.isIndeterminate = TransferState.progressPercent < 0
        if (TransferState.progressPercent >= 0) progressBar.progress = TransferState.progressPercent
        cancelButton.visibility = View.VISIBLE
    }

    fun onTransferFinished() {
        window.clearFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        progressBar.visibility = View.GONE; cancelButton.visibility = View.GONE
        setEnabledLook(cancelButton, true)
        setStatus(TransferState.summary ?: "完了")
        showTab(if (TransferState.upload) "saved" else "queue")
        loadFetchedKeys(); loadPcKeys()
    }

    /** 取得済みの録画の目印を読み直す(録画の一覧の「取得済み」の印と、「すべて選択」で飛ばすのに使う)。 */
    private fun loadFetchedKeys() {
        runPython("fetched_keys", dataDir.absolutePath) { raw ->
            try {
                val list = JSONArray(raw); val keys = HashSet<String>()
                for (i in 0 until list.length()) keys.add(list.getString(i))
                if (keys != fetchedKeys) { fetchedKeys = keys; if (tab == "rec") showTab("rec") else renderPage("rec") }
            } catch (_: Throwable) {}
        }
    }

    /** PCの保存先フォルダにすでにある録画を聞く(PCにつながらないとき・PC受信ソフトが古いときは、何も変えない)。 */
    private fun loadPcKeys() {
        if (!pcConfigured()) return
        val host = prefs().getString("host", "") ?: ""; val port = prefs().getString("port", "8765") ?: "8765"; val token = prefs().getString("token", "") ?: ""
        TransferState.io.execute {
            val raw = try { python.getModule("android_api").callAttr("pc_library", dataDir.absolutePath, host, port, token).toString() } catch (_: Throwable) { "" }
            main.post {
                try {
                    val r = JSONObject(raw)
                    if (!r.optBoolean("supported")) return@post
                    val list = r.optJSONArray("keys") ?: JSONArray(); val keys = HashSet<String>()
                    for (i in 0 until list.length()) keys.add(list.getString(i))
                    if (keys != pcKeys && TransferState.current === this) { pcKeys = keys; if (tab == "rec") showTab("rec") else renderPage("rec") }
                } catch (_: Throwable) {}
            }
        }
    }

    private fun keyOfRecording(item: JSONObject): String = item.optString("id") + "|" + item.optString("title")
    private fun isOnPc(item: JSONObject): Boolean = pcKeys.contains(keyOfRecording(item))
    private fun isFetched(item: JSONObject): Boolean = fetchedKeys.contains(keyOfRecording(item)) || isOnPc(item)

    private fun runPython(method: String, vararg args: String, done: (String) -> Unit) {
        TransferState.quick.execute {
            try {
                val result = python.getModule("android_api").callAttr(method, *args).toString()
                main.post { if (TransferState.current === this) done(result) }
            } catch (t: Throwable) {
                main.post { setStatus("エラー: ${t.message ?: t.javaClass.simpleName}") }
            }
        }
    }

    private fun pcConfigured(): Boolean = !prefs().getString("host", "").isNullOrBlank() && !prefs().getString("token", "").isNullOrBlank()

    /** 自宅PCの取得係を呼ぶ。検索は時間がかかるので、一覧取得などを待たせない別の列で行う。 */
    private fun pcCall(method: String, path: String, payload: JSONObject?, done: (JSONObject) -> Unit) {
        val host = prefs().getString("host", "") ?: ""
        val port = prefs().getString("port", "8765") ?: "8765"
        val token = prefs().getString("token", "") ?: ""
        TransferState.io.execute {
            val reply = try {
                JSONObject(python.getModule("android_api").callAttr("pc_agent", dataDir.absolutePath, host, port, token, method, path, payload?.toString() ?: "").toString())
            } catch (t: Throwable) {
                JSONObject().put("ok", false).put("error", JSONObject().put("type", "エラー").put("message", t.message ?: t.javaClass.simpleName).put("traceback", ""))
            }
            main.post { if (TransferState.current === this) done(reply) }
        }
    }

    private fun errorText(r: JSONObject): String = r.optJSONObject("error")?.optString("message")?.takeIf { it.isNotBlank() } ?: "原因不明のエラー"

    private fun showError(r: JSONObject) {
        val e = r.optJSONObject("error")
        setStatus("${e?.optString("type") ?: "エラー"}: ${e?.optString("message") ?: r}")
        val details = e?.optString("traceback") ?: ""
        if (details.isNotBlank()) {
            content.removeAllViews()
            heading("エラーの詳細")
            addBlock(card().apply { addView(label(details, 11f, cSub).apply { setTextIsSelectable(true) }) })
        }
    }

    private fun resultCard() {
        val text = TransferState.details ?: return
        addBlock(card().apply {
            addView(label("前回の結果", 13f, cWarn, true))
            addView(label(text, 13f, cText).apply { setTextIsSelectable(true); setPadding(0, dp(6), 0, dp(8)) })
            addView(secondaryButton("閉じる") { TransferState.details = null; showTab(tab) })
        })
    }

    // ---------------------------------------------------------------- レコーダー

    private fun currentBrowse(): BrowseTab? = browseTabs.getOrNull(browseIndex)

    private fun renderRecorder() {
        tabStrip = null
        if (browseTabs.isNotEmpty()) renderBrowseStrip()
        val t = currentBrowse()
        if (t == null) { renderRecorderPicker(); return }
        heading(t.title())
        if (t.viaPc) note("自宅PC経由で見ています。ここで選んだ録画は、自宅PCが取得して自宅PCに保存します。")
        if (t.parents.isNotEmpty()) note(t.server.optString("name") + " › " + t.parents.drop(1).joinToString(" › ") { it.second }.let { if (it.isBlank()) t.folderTitle else "$it › ${t.folderTitle}" })
        val up = secondaryButton("↑ 上のフォルダ") { goUp() }
        setEnabledLook(up, t.folder != "0")
        val hasRecordings = (0 until t.entries.length()).any { t.entries.getJSONObject(it).optString("kind") != "container" }
        if (hasRecordings) {
            addBlock(buttonRow(up, secondaryButton("並び替え ▾") { chooseSort() }), 8)
            // このフォルダの録画をまとめて選ぶ。全部選んであるときは、解除のボタンになる
            val here = (0 until t.entries.length()).map { t.entries.getJSONObject(it) }.filter { it.optString("kind") != "container" }
            val keyOf = { item: JSONObject -> t.server.optString("location") + "|" + item.optString("id") }
            // 取得済みの録画は、まとめて選ぶときには飛ばす(もう一度取得したいものは、1件ずつチェックを入れる)
            val fresh = here.filter { !isFetched(it) }
            val done = here.size - fresh.size
            val allChosen = if (fresh.isNotEmpty()) fresh.all { selected.containsKey(keyOf(it)) } else here.any { selected.containsKey(keyOf(it)) }
            val pickText = when {
                allChosen -> "このフォルダの選択を解除"
                fresh.isEmpty() -> "すべて取得済みです（${here.size} 件）"
                done > 0 -> "まだ取得していない ${fresh.size} 件を選択（取得済み・PCにある ${done} 件は飛ばす）"
                else -> "すべて選択（${here.size} 件）"
            }
            addBlock(secondaryButton(pickText) {
                if (allChosen) here.forEach { selected.remove(keyOf(it)) }
                else fresh.forEach { selected[keyOf(it)] = JSONObject(it.toString()).put("location", t.server.optString("location")).put("server", t.server.optString("name")).put("via_pc", t.viaPc) }
                showTab("rec")
            }, 8)
        } else addBlock(up, 8)
        if (t.loading) { note("読み込んでいます…"); updateSelectAction(); return }
        if (t.entries.length() == 0) note("このフォルダには何もありません。")
        val folders = ArrayList<JSONObject>(); val recordings = ArrayList<JSONObject>()
        for (i in 0 until t.entries.length()) {
            val item = t.entries.getJSONObject(i)
            if (item.optString("kind") == "container") folders.add(item) else recordings.add(item)
        }
        if (folders.isNotEmpty()) note("フォルダを長押しすると、新しいタブで開きます。")
        for (item in folders) {
            addBlock(card().apply {
                addView(label("📁 ${item.optString("title")}", 15f, cText, true))
                // 件数を教えてくれないレコーダーでは、0件と誤解されないよう何も出さない
                if (!item.isNull("child_count")) addView(label("${item.optInt("child_count")} 件", 12f, cSub))
                background = RippleDrawable(ColorStateList.valueOf(0x22000000), rounded(cCard, 10, cLine), null)
                setOnClickListener { openFolder(t, item) }
                setOnLongClickListener { openFolderInNewTab(t, item); true }
            }, 8)
        }
        if (recordings.isNotEmpty()) note("${recordings.size} 件 ／ ${sortTitles[sortMode]}")
        for (item in sortedRecordings(recordings)) {
            val key = t.server.optString("location") + "|" + item.optString("id")
            val box = CheckBox(this).apply { isChecked = selected.containsKey(key); buttonTintList = ColorStateList.valueOf(cPrimary) }
            box.setOnCheckedChangeListener { _, checked ->
                if (checked) selected[key] = JSONObject(item.toString()).put("location", t.server.optString("location")).put("server", t.server.optString("name")).put("via_pc", t.viaPc)
                else selected.remove(key)
                updateSelectAction()
            }
            val quality = if (!item.isNull("quality")) item.optString("quality") else if (item.optBoolean("original")) "オリジナル" else "変換"
            val texts = LinearLayout(this).apply { orientation = LinearLayout.VERTICAL }
            texts.addView(label(item.optString("title"), 15f, cText, true))
            texts.addView(label(listOf(shortDate(item.optString("date")), item.optString("duration"), item.optString("channel")).filter { it.isNotBlank() && it != "null" }.joinToString("  "), 12f, cSub))
            texts.addView(label("${formatSize(item.optLong("size"))} / $quality", 12f, cSub))
            if (isOnPc(item)) texts.addView(label("✓ PCにあります", 12f, cGood, true))
            else if (isFetched(item)) texts.addView(label("✓ 取得済み", 12f, cGood, true))
            val row = LinearLayout(this).apply {
                orientation = LinearLayout.HORIZONTAL; gravity = Gravity.CENTER_VERTICAL
                background = RippleDrawable(ColorStateList.valueOf(0x22000000), rounded(cCard, 10, cLine), null)
                setPadding(dp(6), dp(10), dp(14), dp(10))
                setOnClickListener { box.isChecked = !box.isChecked }
            }
            row.addView(box)
            row.addView(texts, LinearLayout.LayoutParams(0, -2, 1f))
            addBlock(row, 8)
        }
        updateSelectAction()
    }

    /** 開いているフォルダのタブ一覧(横に流せる)。 */
    private fun renderBrowseStrip() {
        val strip = LinearLayout(this).apply { orientation = LinearLayout.HORIZONTAL; gravity = Gravity.CENTER_VERTICAL }
        browseTabs.forEachIndexed { i, t ->
            val on = i == browseIndex
            val chipRow = LinearLayout(this).apply {
                orientation = LinearLayout.HORIZONTAL; gravity = Gravity.CENTER_VERTICAL
                background = RippleDrawable(ColorStateList.valueOf(0x22000000), if (on) rounded(cPrimary, 16) else rounded(cCard, 16, cLine), null)
                setPadding(dp(12), dp(6), dp(if (on) 6 else 12), dp(6))
                setOnClickListener { browseIndex = i; showTab("rec") }
            }
            chipRow.addView(label(t.title().take(14), 13f, if (on) 0xFFFFFFFF.toInt() else cText, on))
            if (on) chipRow.addView(TextView(this).apply {
                text = "×"; textSize = 16f; setTextColor(0xFFFFFFFF.toInt()); setPadding(dp(10), 0, dp(8), 0)
                setOnClickListener { closeBrowseTab(i) }
            })
            strip.addView(chipRow, LinearLayout.LayoutParams(-2, -2).apply { rightMargin = dp(6) })
        }
        strip.addView(TextView(this).apply {
            text = "＋"; textSize = 16f; gravity = Gravity.CENTER
            val on = browseIndex < 0
            setTextColor(if (on) 0xFFFFFFFF.toInt() else cPrimary)
            background = RippleDrawable(ColorStateList.valueOf(0x22000000), if (on) rounded(cPrimary, 16) else rounded(cCard, 16, cPrimary), null)
            setPadding(dp(14), dp(5), dp(14), dp(5))
            setOnClickListener { browseIndex = -1; showTab("rec") }
        })
        val scroller = HorizontalScrollView(this).apply { isHorizontalScrollBarEnabled = false; addView(strip) }
        tabStrip = scroller
        addBlock(scroller, 10)
    }

    private fun renderRecorderPicker() {
        heading("レコーダーを選ぶ")
        note("スマホをレコーダーと同じWi-Fiにつないでから検索します。")
        addBlock(primaryButton("レコーダーを検索") { discover() })
        note("外出先から自宅のレコーダーを使うときは、自宅PCに代わりに取得してもらえます（PC受信ソフトの取得係）。")
        val viaPcButton = secondaryButton("自宅PC経由で検索（外出先から）") { discoverViaPc() }
        setEnabledLook(viaPcButton, pcConfigured())
        addBlock(viaPcButton, 6)
        for (i in 0 until servers.length()) {
            val s = servers.getJSONObject(i)
            addBlock(card().apply {
                addView(label(s.optString("name") + (if (s.optBoolean("via_pc")) "（自宅PC経由）" else ""), 15f, cText, true))
                addView(label("${s.optString("manufacturer")} ${s.optString("model")} / ${s.optString("profile")}", 12f, cSub))
                background = RippleDrawable(ColorStateList.valueOf(0x22000000), rounded(cCard, 10, cLine), null)
                setOnClickListener {
                    val t = BrowseTab(s)
                    browseTabs.add(t); browseIndex = browseTabs.lastIndex
                    browse(t)
                }
            })
        }
        if (!hasCredentials()) note("鍵（credentials.env）がまだ読み込まれていません。「設定」から読み込んでください。")
        updateSelectAction()
    }

    private fun shortDate(text: String): String = if (text.length >= 16 && text[10] == 'T') text.substring(0, 16).replace('T', ' ') else text

    private fun durationSeconds(text: String): Long {
        var total = 0L
        for (part in text.split(':')) total = total * 60 + (part.trim().substringBefore('.').toLongOrNull() ?: 0L)
        return total
    }

    private fun sortedRecordings(items: List<JSONObject>): List<JSONObject> = when (sortMode) {
        1 -> items.sortedByDescending { it.optString("date") }
        2 -> items.sortedBy { it.optString("date") }
        3 -> items.sortedBy { it.optString("title") }
        4 -> items.sortedByDescending { it.optLong("size") }
        5 -> items.sortedByDescending { durationSeconds(it.optString("duration")) }
        else -> items
    }

    private fun chooseSort() {
        AlertDialog.Builder(this)
            .setTitle("録画の並び順")
            .setSingleChoiceItems(sortTitles.toTypedArray(), sortMode) { dialog, which ->
                sortMode = which; prefs().edit().putInt("sort_mode", which).apply()
                dialog.dismiss()
                if (tab == "rec") showTab("rec")
            }
            .setNegativeButton("閉じる", null)
            .show()
    }

    private fun updateSelectAction() {
        if (tab != "rec") return
        setAction(if (selected.isEmpty()) null else primaryButton("選択した ${selected.size} 件を保存リストへ") { addSelectedToQueue() })
    }

    private fun discover() {
        setStatus("レコーダーを検索しています…")
        runPython("discover", dataDir.absolutePath) { raw ->
            val r = JSONObject(raw)
            if (!r.optBoolean("ok")) { showError(r); return@runPython }
            // 自宅PC経由で見つけた分は残し、このWi-Fiで見つけた分だけ入れ替える
            val merged = JSONArray()
            val found = r.optJSONArray("servers") ?: JSONArray()
            for (i in 0 until found.length()) merged.put(found.getJSONObject(i))
            for (i in 0 until servers.length()) if (servers.getJSONObject(i).optBoolean("via_pc")) merged.put(servers.getJSONObject(i))
            servers = merged
            setStatus(if (found.length() == 0) "レコーダーが見つかりません。同じWi-Fiにつながっているか確認してください。" else "${servers.length()} 台見つかりました。使うレコーダーを押してください。")
            if (tab == "rec") showTab("rec")
        }
    }

    private fun discoverViaPc() {
        if (!pcConfigured()) { setStatus("先に「設定」でPCのアドレスと合言葉を入力してください"); return }
        setStatus("自宅PCに問い合わせています…")
        pcCall("GET", "/agent/info", null) { info ->
            if (!info.optBoolean("ok")) { setStatus(errorText(info)); return@pcCall }
            if (!info.optBoolean("available")) { setStatus("自宅PCの取得係が使えません: ${info.optString("reason")}"); return@pcCall }
            if (!info.optBoolean("credentials")) { setStatus("自宅PC側に鍵がありません。PC受信ソフトの「鍵を読み込む」で credentials.env を読み込んでください。"); return@pcCall }
            setStatus("自宅PCがレコーダーを探しています…")
            pcCall("POST", "/agent/discover", JSONObject()) { r ->
                if (!r.optBoolean("ok")) { setStatus(errorText(r)); return@pcCall }
                val merged = JSONArray()
                for (i in 0 until servers.length()) if (!servers.getJSONObject(i).optBoolean("via_pc")) merged.put(servers.getJSONObject(i))
                val found = r.optJSONArray("servers") ?: JSONArray()
                for (i in 0 until found.length()) merged.put(found.getJSONObject(i).put("via_pc", true))
                servers = merged
                setStatus(if (found.length() == 0) "自宅PCからはレコーダーが見つかりませんでした。レコーダーの電源とネットワークを確認してください。"
                          else "自宅PC経由で ${found.length()} 台見つかりました。使うレコーダーを押してください。")
                if (tab == "rec") showTab("rec")
            }
        }
    }

    private fun browse(t: BrowseTab) {
        t.loading = true
        setStatus(if (t.viaPc) "自宅PC経由でフォルダを読み込んでいます…" else "フォルダを読み込んでいます…")
        if (tab == "rec") showTab("rec")
        val handle: (JSONObject) -> Unit = handle@{ r ->
            t.loading = false
            if (!r.optBoolean("ok")) {
                t.entries = JSONArray()
                if (tab == "rec") showTab("rec")
                showError(r); return@handle
            }
            t.entries = r.optJSONArray("entries") ?: JSONArray()
            if (currentBrowse() === t) setStatus("${t.title()}: ${t.entries.length()} 件")
            if (tab == "rec" && currentBrowse() === t) showTab("rec")
        }
        if (t.viaPc) { pcCall("POST", "/agent/browse", JSONObject().put("location", t.server.optString("location")).put("id", t.folder), handle); return }
        runPython("browse", dataDir.absolutePath, t.server.optString("location"), t.folder) { raw ->
            handle(JSONObject(raw))
        }
    }

    private fun openFolder(t: BrowseTab, item: JSONObject) {
        t.parents.add(t.folder to t.folderTitle)
        t.folder = item.optString("id"); t.folderTitle = item.optString("title")
        t.entries = JSONArray()
        browse(t)
    }

    private fun openFolderInNewTab(from: BrowseTab, item: JSONObject) {
        val t = BrowseTab(from.server)
        t.parents.addAll(from.parents); t.parents.add(from.folder to from.folderTitle)
        t.folder = item.optString("id"); t.folderTitle = item.optString("title")
        browseTabs.add(browseIndex + 1, t); browseIndex += 1
        Toast.makeText(this, "新しいタブで開きました", Toast.LENGTH_SHORT).show()
        browse(t)
    }

    private fun closeBrowseTab(index: Int) {
        if (index !in browseTabs.indices) return
        browseTabs.removeAt(index)
        browseIndex = if (browseTabs.isEmpty()) -1 else index.coerceAtMost(browseTabs.lastIndex)
        showTab("rec")
    }

    /** 1つ上の階層へ。戻れたら true。 */
    private fun goUp(): Boolean {
        val t = currentBrowse() ?: return false
        if (t.parents.isEmpty()) return false
        val (id, title) = t.parents.removeAt(t.parents.lastIndex)
        t.folder = id; t.folderTitle = title; t.entries = JSONArray()
        browse(t)
        return true
    }

    // ---------------------------------------------------------------- 戻るボタン

    @Deprecated("Deprecated in Android API; kept so the back button works on all supported versions")
    override fun onBackPressed() {
        if (tab == "queue" && queueEditing) { queueEditing = false; showTab("queue"); return }
        // フォルダの中にいるときは1つ上へ。いきなりアプリを閉じない
        if (tab == "rec") {
            if (currentBrowse() != null && goUp()) return
            if (currentBrowse() == null && browseTabs.isNotEmpty()) { browseIndex = browseTabs.lastIndex; showTab("rec"); return }
        } else { showTab("rec"); return }
        if (TransferState.active.get()) {
            Toast.makeText(this, "取得・送信は続いています", Toast.LENGTH_SHORT).show()
            moveTaskToBack(true); return
        }
        val now = System.currentTimeMillis()
        if (now - lastBackPress < 2500) { finish(); return }
        lastBackPress = now
        Toast.makeText(this, "もう一度押すと終了します", Toast.LENGTH_SHORT).show()
    }

    private fun addSelectedToQueue() {
        var added = 0
        selected.values.forEach { item ->
            val known = TransferState.queue.any { it.optString("location") == item.optString("location") && it.optString("id") == item.optString("id") && it.optString("state", "wait") != "done" }
            if (!known) { TransferState.queue.add(JSONObject(item.toString()).put("state", "wait").put("message", "")); added++ }
        }
        selected.clear()
        setStatus("保存リストに ${added} 件追加しました。「保存リスト」で取得を始められます。")
        renderPage("queue")
        showTab("rec")
    }

    // ---------------------------------------------------------------- 保存リスト

    private fun renderQueue() {
        val queue = TransferState.queue
        TransferState.persistQueue(dataDir)      // リストが変わるたびに描き直すので、ここで残しておけば取りこぼさない
        val busy = TransferState.active.get()
        resultCard()
        heading("保存リスト")
        note("取得方法: ${saveModeTitles[saveMode]}" + (if (saveMode == 1 && deleteAfterSend) "（確認後スマホから削除）" else "") + " ／「設定」で変更できます")
        val tree = treeUri()
        if (saveMode != 2) note(if (tree != null) "保存先: ${Saf.label(tree)}" else "保存先: アプリ内（アプリをアンインストールすると録画も消えます。「設定」で保存先フォルダを選べます）")
        renderPcJob()
        if (queue.isEmpty()) { queueEditing = false; note("まだ何も入っていません。「レコーダー」で録画を選んで追加してください。") }
        queue.forEachIndexed { i, item ->
            val state = item.optString("state", "wait")
            val (chipText, chipColor) = when (state) {
                "run" -> "取得中" to cPrimary
                "done" -> "終わりました" to cGood
                "note" -> "要確認" to cWarn
                "fail" -> "失敗" to cBad
                else -> (if (item.optBoolean("via_pc")) "自宅PCに頼む" else "待機中") to cSub
            }
            val removable = state != "run"      // 取得中の1本だけは消せない(止めるなら「中断」)
            addBlock(card().apply {
                val top = LinearLayout(this@MainActivity).apply { orientation = LinearLayout.HORIZONTAL; gravity = Gravity.CENTER_VERTICAL }
                top.addView(label("${i + 1}. ${item.optString("title")}", 15f, cText, true), LinearLayout.LayoutParams(0, -2, 1f))
                if (queueEditing && removable) {
                    // 消すモード: 右端の×を押すと、確認なしでリストから外す
                    top.addView(TextView(this@MainActivity).apply {
                        text = "×"; textSize = 20f; gravity = Gravity.CENTER; setTextColor(0xFFFFFFFF.toInt())
                        background = RippleDrawable(ColorStateList.valueOf(0x33000000), rounded(cBad, 16), null)
                        setOnClickListener {
                            item.put("skip", true)      // 取得の途中でも、まだ始まっていなければ飛ばされる
                            TransferState.queue.remove(item)
                            if (TransferState.queue.none { it.optString("state", "wait") != "run" }) queueEditing = false
                            showTab("queue")
                        }
                    }, LinearLayout.LayoutParams(dp(32), dp(32)).apply { leftMargin = dp(8) })
                } else top.addView(chip(chipText, chipColor), LinearLayout.LayoutParams(-2, -2).apply { leftMargin = dp(8) })
                setOnLongClickListener { if (!queueEditing) { queueEditing = true; showTab("queue") }; true }
                if (queueEditing && removable) {
                    val wiggle = ObjectAnimator.ofFloat(this, "rotation", -0.7f, 0.7f).apply {
                        duration = 110; repeatMode = ValueAnimator.REVERSE; repeatCount = ValueAnimator.INFINITE; startDelay = (i % 3) * 35L
                    }
                    addOnAttachStateChangeListener(object : View.OnAttachStateChangeListener {
                        override fun onViewAttachedToWindow(v: View) { wiggle.start() }
                        override fun onViewDetachedFromWindow(v: View) { wiggle.cancel() }
                    })
                }
                addView(top)
                addView(label("${item.optString("server")} / ${shortDate(item.optString("date"))}  ${formatSize(item.optLong("size"))}", 12f, cSub))
                val message = item.optString("message")
                if (message.isNotBlank()) addView(label(message, 12f, if (state == "done") cGood else if (state == "fail") cBad else cWarn).apply { setPadding(0, dp(4), 0, 0); setTextIsSelectable(true) })
            }, 8)
        }
        if (queue.isNotEmpty()) {
            if (queueEditing) addBlock(primaryButton("消すモードを終わる") { queueEditing = false; showTab("queue") }, 12)
            else note("項目を長押しすると、消すモードになります（×で外せます）。")
        }
        if (queue.isNotEmpty() && !busy && !queueEditing) {
            addBlock(buttonRow(
                secondaryButton("終わったものを消す") { TransferState.queue.removeAll { it.optString("state") == "done" }; showTab("queue") },
                secondaryButton("すべて消す") { TransferState.queue.clear(); showTab("queue") }
            ), 12)
        }
        val failedCount = queue.count { it.optString("state") == "fail" }
        if (failedCount > 0 && !busy && !queueEditing) {
            // 待機中のものは置いたまま、失敗したものだけをもう一度取得する
            addBlock(secondaryButton("失敗した ${failedCount} 件だけやり直す") { startQueueSave(states = listOf("fail")) }, 8)
        }
        val todo = queue.count { it.optString("state", "wait") in listOf("wait", "fail") }
        val start = primaryButton(if (busy) "取得中です…" else if (todo > 0) "取得開始（${todo} 件）" else "取得開始") { startQueueSave() }
        setEnabledLook(start, !busy && todo > 0)
        setAction(start)
    }

    private fun startQueueSave(spaceChecked: Boolean = false, states: List<String> = listOf("wait", "fail")) {
        if (TransferState.active.get()) return
        val forPc = TransferState.queue.filter { it.optBoolean("via_pc") && it.optString("state", "wait") in states }
        if (forPc.isNotEmpty()) { submitToPc(forPc, states); return }
        val items = TransferState.queue.filter { !it.optBoolean("via_pc") && it.optString("state", "wait") in states }
        if (items.isEmpty()) { setStatus("取得するものがありません"); return }
        if (!hasCredentials()) { setStatus("先に「設定」で鍵（credentials.env）を読み込んでください"); return }
        val mode = saveMode
        val pcMode = when (mode) { 1 -> "tee"; 2 -> "direct"; else -> "" }
        val pcHost = prefs().getString("host", "") ?: ""
        val pcPort = prefs().getString("port", "8765") ?: "8765"
        val pcToken = prefs().getString("token", "") ?: ""
        val pcDelete = deleteAfterSend
        val sidecar = writeSidecar
        if (mode != 0 && (pcHost.isBlank() || pcToken.isBlank())) { setStatus("先に「設定」でPCのアドレスと合言葉を入力してください"); return }
        val tree = if (mode != 2) treeUri() else null
        val resolver = applicationContext.contentResolver
        if (!spaceChecked && mode != 2 && tree == null) {
            // スマホに置く方式では、始める前に空き容量を見ておく(申告サイズは目安なので余裕を足す)
            val sizes = items.map { it.optLong("size") }.filter { it > 0 }
            val need = if (mode == 1 && pcDelete) (sizes.maxOrNull() ?: 0L) else sizes.sum()
            val withMargin = need + need / 10 + 200L * 1024 * 1024
            val free = recordingsDir.usableSpace
            if (need > 0 && withMargin > free) {
                AlertDialog.Builder(this)
                    .setTitle("スマホの空き容量が足りない可能性があります")
                    .setMessage("必要な目安: 約${formatSize(withMargin)}（余裕を含む）\nスマホの空き: ${formatSize(free)}\n\n" +
                        (if (mode == 1 && pcDelete) "1本ごとにPCへ送って削除する設定なので、いちばん大きい1本ぶんで計算しています。" else "保存リスト全体の合計で計算しています。") +
                        "\n足りなくなった録画は、取得の前に止まります。")
                    .setPositiveButton("それでも始める") { _, _ -> startQueueSave(true, states) }
                    .setNegativeButton("やめる", null)
                    .show()
                return
            }
        }
        val app = applicationContext
        val dataPath = dataDir.absolutePath
        val outDir = recordingsDir
        val py = python
        items.forEach { it.put("state", "wait").put("message", "") }
        TransferState.begin(app, dataDir, "受信", false, "取得を始めます（${items.size} 件）")
        window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        showProgress(); showTab("queue")
        TransferState.worker.execute {
            var success = 0; var failed = 0; var notes = 0; var stopped = false
            for ((idx, item) in items.withIndex()) {
                if (TransferState.cancelRequested.get()) { stopped = true; break }
                if (item.optBoolean("skip")) continue       // 待っている間にリストから外された
                val title = item.optString("title", "recording")
                val safeTitle = title.replace(Regex("[^\\p{L}\\p{N}._ -]"), "_").take(70).ifBlank { "recording" }
                val dest = File(outDir, "${safeTitle}_${System.currentTimeMillis()}.ts")
                main.post {
                    item.put("state", "run").put("message", "")
                    TransferState.headline = "取得中 ${idx + 1}/${items.size}: $title"
                    TransferState.progressText = "準備しています…"; TransferState.progressPercent = -1
                    TransferState.current?.let { it.showProgress(); if (it.tab == "queue") it.showTab("queue") }
                }
                var state = "fail"
                var message = ""
                var partDoc: Uri? = null          // 選んだ保存先フォルダに作った、書きかけのファイル
                var removedHere = false
                val place = if (tree != null) "保存先フォルダ" else "スマホ"
                try {
                    val raw: String
                    if (tree != null) {
                        val created = try { Saf.create(resolver, tree, dest.name + ".part") }
                            catch (t: Throwable) { throw IllegalStateException("保存先フォルダに書き込めません。外付けHDDなどが接続されているか、「設定」の保存先を確認してください") }
                        partDoc = created
                        val writeFd = Saf.fd(resolver, created, "w")
                        val readFd = try { Saf.fd(resolver, created, "r") } catch (_: Throwable) { -1 }
                        raw = py.getModule("android_api").callAttr("save", dataPath, item.optString("location"), item.optString("id"),
                            dest.name, sidecar, pcMode, pcHost, pcPort, pcToken, pcDelete, writeFd, readFd).toString()
                    } else {
                        raw = py.getModule("android_api").callAttr("save", dataPath, item.optString("location"), item.optString("id"),
                            dest.absolutePath, sidecar, pcMode, pcHost, pcPort, pcToken, pcDelete).toString()
                    }
                    val r = JSONObject(raw)
                    if (tree != null && partDoc != null) {
                        if (r.optBoolean("ok")) {
                            // 書き終わったので名前を確定し、番組情報も同じフォルダに置く
                            val finalDoc = Saf.rename(resolver, partDoc, dest.name); partDoc = null
                            val info = r.optString("sidecar_text")
                            val infoDoc = if (info.isNotEmpty()) try { Saf.writeText(resolver, tree, dest.name + ".diga.json", info) } catch (_: Throwable) { null } else null
                            val sentOk = r.optJSONObject("pc")?.optBoolean("sent") == true
                            if (mode == 1 && pcDelete && sentOk) {
                                removedHere = Saf.delete(resolver, finalDoc)
                                if (infoDoc != null) Saf.delete(resolver, infoDoc)
                            }
                        } else { Saf.delete(resolver, partDoc); partDoc = null }
                    }
                    if (r.optBoolean("ok")) {
                        val pc = r.optJSONObject("pc")
                        if (pc == null) { state = "done"; message = "${place}に保存しました" }
                        else if (!pc.optBoolean("sent")) { state = "note"; message = "${place}には保存しましたが、PCへは送れていません（${pc.optString("message")}）。「保存済み」から送り直せます" }
                        else {
                            state = "done"
                            message = when {
                                mode == 2 -> "PCに保存しました（スマホには保存していません）"
                                pc.optBoolean("deleted") || removedHere -> "PCに保存し、${place}からは削除しました"
                                else -> "PCと${place}に保存しました"
                            } + (if (pc.optString("message").isNotEmpty()) "／${pc.optString("message")}" else "")
                        }
                    } else {
                        message = r.optJSONObject("error")?.optString("message") ?: "原因不明のエラー"
                    }
                } catch (t: Throwable) {
                    message = t.message ?: t.javaClass.simpleName
                    partDoc?.let { Saf.delete(resolver, it) }     // 書きかけを残さない
                }
                if (TransferState.cancelRequested.get() && state == "fail") { state = "wait"; message = "中断しました"; stopped = true }
                when (state) { "done" -> success++; "note" -> notes++; "fail" -> failed++ }
                val finalState = state; val finalMessage = message
                main.post {
                    item.put("state", finalState).put("message", finalMessage)
                    TransferState.current?.let { if (it.tab == "queue") it.showTab("queue") }
                }
                if (stopped) break
            }
            val summary = (if (stopped) "中断しました。" else "取得が終わりました。") + "完了 ${success} 件 / 失敗 ${failed} 件" + (if (notes > 0) " / 要確認 ${notes} 件" else "")
            main.post { TransferState.end(app, if (stopped) "取得を中断しました" else "取得が終わりました", summary, null) }
        }
    }

    // ---------------------------------------------------------------- 自宅PC経由の取得

    /** 自宅PC経由で選んだ録画を、自宅PCに頼む。頼んだ後はスマホを閉じても自宅PCが続ける。 */
    private fun submitToPc(items: List<JSONObject>, states: List<String> = listOf("wait", "fail")) {
        val list = JSONArray()
        items.forEach { list.put(JSONObject().put("location", it.optString("location")).put("id", it.optString("id")).put("title", it.optString("title"))
            .put("date", it.optString("date")).put("size", it.optLong("size")).put("channel", it.optString("channel")).put("duration", it.optString("duration"))) }
        setStatus("自宅PCに取得を頼んでいます…")
        pcCall("POST", "/agent/fetch", JSONObject().put("items", list).put("sidecar", writeSidecar)) { r ->
            if (!r.optBoolean("ok")) {
                items.forEach { it.put("state", "fail").put("message", errorText(r)) }
                setStatus("自宅PCに頼めませんでした: ${errorText(r)}")
                if (tab == "queue") showTab("queue")
                return@pcCall
            }
            TransferState.queue.removeAll(items.toSet())
            setStatus("自宅PCに ${items.size} 件の取得を頼みました。このあとはアプリを閉じても、自宅PCが取得を続けます。")
            updateTabs(); startPcPolling()
            // このWi-Fiのレコーダーから取得する分が残っていれば、続けて始める
            val rest = TransferState.queue.any { !it.optBoolean("via_pc") && it.optString("state", "wait") in states }
            if (rest) startQueueSave(states = states) else if (tab == "queue") showTab("queue")
        }
    }

    /** 自宅PCでの取得の様子を、数秒おきに聞きに行く。 */
    private fun startPcPolling() {
        if (pcPolling || !pcConfigured()) return
        pcPolling = true
        pollPcOnce()
    }

    private fun pollPcOnce() {
        pcCall("GET", "/agent/status", null) { r ->
            if (!r.optBoolean("ok")) {
                // 外出先では電波が切れることもあるので、聞けなかったときは表示を残して、少し間をあけて聞き直す
                if (pcJob != null) pcJobText = "自宅PCに問い合わせできません（${errorText(r)}）"
                val keep = pcJob?.optBoolean("active") == true
                pcPolling = keep
                if (keep) main.postDelayed({ if (TransferState.current === this) pollPcOnce() }, 15000)
                if (tab == "queue") renderPage("queue")
                return@pcCall
            }
            val before = pcJob?.toString()
            pcJob = r; pcJobText = ""
            val jobItems = r.optJSONArray("items") ?: JSONArray()
            for (i in 0 until jobItems.length()) {
                val item = jobItems.getJSONObject(i)
                val name = item.optString("name")
                // 終わった録画は、スマホ側の記録(CSVや「PCへ送った記録」)にも残す
                if (item.optString("state") == "done" && name.isNotEmpty() && pcNoted.add(name)) runPython("history_note", dataDir.absolutePath, item.toString()) { savedLoaded = false; loadFetchedKeys() }
            }
            if (before != r.toString() && tab == "queue") renderPage("queue")
            if (r.optBoolean("active")) main.postDelayed({ if (TransferState.current === this) pollPcOnce() }, 4000)
            else pcPolling = false
        }
    }

    private fun renderPcJob() {
        val job = pcJob ?: return
        val jobItems = job.optJSONArray("items") ?: JSONArray()
        if (jobItems.length() == 0 && pcJobText.isBlank()) return
        val active = job.optBoolean("active")
        heading("自宅PCでの取得")
        if (pcJobText.isNotBlank()) addBlock(label(pcJobText, 13f, cBad), 6)
        val progress = job.optJSONObject("progress")
        for (i in 0 until jobItems.length()) {
            val item = jobItems.getJSONObject(i)
            val (chipText, chipColor) = when (item.optString("state")) {
                "run" -> "取得中" to cPrimary
                "done" -> "終わりました" to cGood
                "fail" -> "失敗" to cBad
                else -> "待機中" to cSub
            }
            addBlock(card().apply {
                val top = LinearLayout(this@MainActivity).apply { orientation = LinearLayout.HORIZONTAL; gravity = Gravity.CENTER_VERTICAL }
                top.addView(label(item.optString("title"), 15f, cText, true), LinearLayout.LayoutParams(0, -2, 1f))
                top.addView(chip(chipText, chipColor), LinearLayout.LayoutParams(-2, -2).apply { leftMargin = dp(8) })
                addView(top)
                if (item.optString("state") == "run" && progress != null) {
                    val written = progress.optLong("written"); val total = progress.optLong("total")
                    addView(label("${formatSize(written)}" + (if (total > 0) " / ${formatSize(total)}（${(written * 100 / total).coerceIn(0, 100)}%）" else ""), 12f, cPrimary))
                }
                val message = item.optString("message")
                if (message.isNotBlank()) addView(label(message, 12f, if (item.optString("state") == "done") cGood else cBad).apply { setTextIsSelectable(true) })
                val name = item.optString("name")
                if (item.optString("state") == "done" && name.isNotBlank()) {
                    if (name in pulledNames()) addView(label("スマホに受け取りました", 12f, cGood))
                    else {
                        pullResults[name]?.let { addView(label("スマホに受け取れませんでした: $it", 12f, cBad).apply { setTextIsSelectable(true) }) }
                        if (!TransferState.active.get()) addView(secondaryButton("スマホに受け取る") { startPull(listOf(item)) },
                            LinearLayout.LayoutParams(-1, -2).apply { topMargin = dp(8) })
                    }
                }
            }, 8)
        }
        val notPulled = (0 until jobItems.length()).map { jobItems.getJSONObject(it) }
            .filter { it.optString("state") == "done" && it.optString("name").isNotBlank() && it.optString("name") !in pulledNames() }
        if (notPulled.size >= 2 && !TransferState.active.get())
            addBlock(secondaryButton("終わった ${notPulled.size} 件をスマホに受け取る") { startPull(notPulled) }, 10)
        val refresh = secondaryButton("様子を更新") { pcPolling = false; startPcPolling() }
        if (active) addBlock(buttonRow(refresh, secondaryButton("自宅PCの取得を中断") {
            pcCall("POST", "/agent/cancel", JSONObject()) { r -> setStatus(if (r.optBoolean("ok")) "自宅PCに中断を頼みました。" else errorText(r)); pcPolling = false; startPcPolling() }
        }), 10)
        val pcFailed = (0 until jobItems.length()).map { jobItems.getJSONObject(it) }.filter { it.optString("state") == "fail" }
        if (!active && pcFailed.isNotEmpty()) addBlock(secondaryButton("失敗した ${pcFailed.size} 件だけやり直す") { retryPcFailed(pcFailed) }, 10)
        if (!active) addBlock(buttonRow(refresh, secondaryButton("終わったものを消す") {
            pcCall("POST", "/agent/clear", JSONObject()) { pcPolling = false; pcJob = null; startPcPolling(); if (tab == "queue") showTab("queue") }
        }), 10)
    }

    /**
     * 自宅PCの保存先にある録画を、スマホ(「設定」で選んだ保存先)に受け取る。
     * 外出先で自宅PCに取得してもらった録画を持ってくるためのもの。モバイル通信のときは、先に確かめる。
     */
    private fun startPull(items: List<JSONObject>, confirmed: Boolean = false) {
        if (TransferState.active.get() || items.isEmpty()) return
        if (!pcConfigured()) { setStatus("先に「設定」でPCのアドレスと合言葉を入力してください"); return }
        val total = items.sumOf { it.optLong("size") }
        val metered = try { (getSystemService(Context.CONNECTIVITY_SERVICE) as ConnectivityManager).isActiveNetworkMetered } catch (_: Throwable) { false }
        if (metered && !confirmed) {
            AlertDialog.Builder(this)
                .setTitle("モバイル通信で受け取りますか？")
                .setMessage("いまはモバイル通信(または通信量に上限のある回線)につながっています。\n" +
                    "受け取る量: ${items.size} 件" + (if (total > 0) "・約 ${formatSize(total)}" else "") +
                    "\n\n通信量が多いので、Wi-Fi のときに受け取るのがおすすめです。")
                .setPositiveButton("受け取る") { _, _ -> startPull(items, true) }
                .setNegativeButton("やめる", null)
                .show()
            return
        }
        val app = applicationContext
        val dataPath = dataDir.absolutePath
        val outDir = recordingsDir
        val py = python
        val tree = treeUri()
        val resolver = applicationContext.contentResolver
        val host = prefs().getString("host", "") ?: ""; val port = prefs().getString("port", "8765") ?: "8765"; val token = prefs().getString("token", "") ?: ""
        val sidecar = writeSidecar
        TransferState.begin(app, dataDir, "受け取り", false, "自宅PCから受け取ります（${items.size} 件）")
        window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        showProgress(); showTab("queue")
        TransferState.worker.execute {
            var success = 0; var failed = 0; var stopped = false
            for ((idx, item) in items.withIndex()) {
                if (TransferState.cancelRequested.get()) { stopped = true; break }
                val name = item.optString("name"); val title = item.optString("title", name)
                main.post {
                    TransferState.headline = "受け取り中 ${idx + 1}/${items.size}: $title"
                    TransferState.progressText = "準備しています…"; TransferState.progressPercent = -1
                    TransferState.current?.showProgress()
                }
                var message = ""
                var partDoc: Uri? = null
                try {
                    val raw: String
                    if (tree != null) {
                        val created = try { Saf.create(resolver, tree, "$name.part") }
                            catch (t: Throwable) { throw IllegalStateException("保存先フォルダに書き込めません。外付けHDDなどが接続されているか、「設定」の保存先を確認してください") }
                        partDoc = created
                        val writeFd = Saf.fd(resolver, created, "w")
                        raw = py.getModule("android_api").callAttr("pc_pull", dataPath, host, port, token, name, name, title,
                            item.optString("id"), sidecar, writeFd).toString()
                    } else {
                        var dest = File(outDir, name)
                        if (dest.exists()) dest = File(outDir, dest.nameWithoutExtension + "_" + System.currentTimeMillis() + "." + dest.extension)
                        raw = py.getModule("android_api").callAttr("pc_pull", dataPath, host, port, token, name, dest.absolutePath, title,
                            item.optString("id"), sidecar).toString()
                    }
                    val r = JSONObject(raw)
                    if (r.optBoolean("ok")) {
                        if (tree != null && partDoc != null) {
                            Saf.rename(resolver, partDoc, name); partDoc = null
                            val info = r.optString("sidecar_text")
                            if (info.isNotEmpty()) try { Saf.writeText(resolver, tree, "$name.diga.json", info) } catch (_: Throwable) {}
                        }
                        success++
                        main.post { markPulled(name); pullResults.remove(name) }
                    } else {
                        message = r.optJSONObject("error")?.optString("message") ?: "原因不明のエラー"
                        if (r.optBoolean("cancelled")) stopped = true
                    }
                } catch (t: Throwable) {
                    message = t.message ?: t.javaClass.simpleName
                }
                partDoc?.let { Saf.delete(resolver, it) }     // 書きかけを残さない
                if (message.isNotEmpty() && !stopped) { failed++; val m = message; main.post { pullResults[name] = m } }
                if (stopped) break
            }
            val summary = (if (stopped) "中断しました。" else "受け取りが終わりました。") + "受け取り ${success} 件" + (if (failed > 0) " / 受け取れなかったもの ${failed} 件" else "")
            main.post {
                savedLoaded = false
                TransferState.end(app, if (stopped) "受け取りを中断しました" else "自宅PCから受け取りました", summary, null)
                loadFetchedKeys()
                if (tab == "queue") showTab("queue")
            }
        }
    }

    /** 自宅PCで失敗した(中断したものを含む)録画だけを、もう一度取得してもらう。 */
    private fun retryPcFailed(failed: List<JSONObject>) {
        setStatus("自宅PCにやり直しを頼んでいます…")
        val after = { n: Int ->
            setStatus(if (n > 0) "自宅PCに ${n} 件のやり直しを頼みました。" else "やり直すものがありませんでした。")
            pcPolling = false; startPcPolling()
        }
        pcCall("POST", "/agent/retry", JSONObject()) { r ->
            if (r.optBoolean("ok")) { after(r.optInt("retried")); return@pcCall }
            if (!errorText(r).contains("入れ替えてください")) { setStatus("自宅PCに頼めませんでした: ${errorText(r)}"); return@pcCall }
            // PC受信ソフトが古くて「やり直し」を知らないときは、同じ録画をもう一度頼む(失敗の行は残る)
            val list = JSONArray()
            failed.forEach { list.put(JSONObject().put("location", it.optString("location")).put("id", it.optString("id")).put("title", it.optString("title"))
                .put("date", it.optString("date")).put("size", it.optLong("size")).put("channel", it.optString("channel")).put("duration", it.optString("duration"))) }
            pcCall("POST", "/agent/fetch", JSONObject().put("items", list).put("sidecar", writeSidecar)) { r2 ->
                if (r2.optBoolean("ok")) after(r2.optInt("added")) else setStatus("自宅PCに頼めませんでした: ${errorText(r2)}")
            }
        }
    }

    private fun cancelTransfer() {
        try {
            TransferState.cancelRequested.set(true)
            File(dataDir, "cancel.request").writeText("cancel")
            setEnabledLook(cancelButton, false)
            TransferState.headline = "中断しています…（区切りのよいところで止まります）"
            showProgress()
        } catch (t: Throwable) { setStatus("中断要求に失敗: ${t.message}") }
    }

    // ---------------------------------------------------------------- 保存済み

    /** 保存先フォルダの中身を調べ、Python側へ渡す形にまとめる(時間がかかるので裏のスレッドで呼ぶ)。 */
    private fun buildListing(tree: Uri?): Triple<String, HashMap<String, String>, String> {
        val docs = HashMap<String, String>()
        if (tree == null) return Triple("", docs, "")
        return try {
            val resolver = applicationContext.contentResolver
            val files = Saf.list(resolver, tree)
            files.forEach { docs[it.optString("name")] = it.optString("uri") }
            // 記録に番組情報が無い録画だけ、番組情報ファイルを読んで補う(別の端末や入れ直す前に取得したもの)
            val known = HashSet<String>()
            val names = JSONArray(python.getModule("android_api").callAttr("history_names", dataDir.absolutePath).toString())
            for (i in 0 until names.length()) known.add(names.getString(i))
            var reads = 0
            for (f in files) {
                val name = f.optString("name")
                if (!name.endsWith(".ts", true) || name in known || reads >= 200) continue
                val info = docs["$name.diga.json"] ?: continue
                f.put("sidecar", Saf.readText(resolver, Uri.parse(info))); reads++
            }
            Triple(JSONArray(files).toString(), docs, "")
        } catch (t: Throwable) {
            Triple("", docs, "保存先フォルダを読めません。外付けHDDなどが接続されているか確認してください。")
        }
    }

    private fun loadSaved() {
        // 前に読み込んだ一覧があればすぐ出し、裏で読み直して変わっていたら描き直す
        if (savedLoaded) renderSaved() else { heading("保存済み"); note("読み込んでいます…") }
        val tree = treeUri()
        TransferState.quick.execute {
            try {
                val (listing, docs, problem) = buildListing(tree)
                val raw = python.getModule("android_api").callAttr("scan_saved", dataDir.absolutePath, recordingsDir.absolutePath, listing).toString()
                main.post {
                    if (TransferState.current !== this) return@post
                    val r = JSONObject(raw)
                    if (!r.optBoolean("ok")) { if (tab == "saved") showError(r); return@post }
                    val rows = r.optJSONArray("rows") ?: JSONArray()
                    val sent = r.optJSONArray("sent_rows") ?: JSONArray()
                    val changed = !savedLoaded || problem != treeProblem || rows.toString() != savedRows.toString() || sent.toString() != sentRows.toString()
                    savedRows = rows; sentRows = sent; savedLoaded = true
                    safDocs.clear(); safDocs.putAll(docs); lastListing = listing; treeProblem = problem
                    if (changed) {
                        content = pages.getValue("saved"); renderingKey = "saved"
                        renderSaved()
                        content = pages.getValue(tab); renderingKey = tab
                    }
                }
            } catch (t: Throwable) {
                main.post { setStatus("エラー: ${t.message ?: t.javaClass.simpleName}") }
            }
        }
    }

    private fun renderSaved() {
        content.removeAllViews()
        val busy = TransferState.active.get()
        resultCard()
        val tree = treeUri()
        heading((if (tree != null) "保存してある録画" else "スマホにある録画") + "（${savedRows.length()} 件）")
        val rows = (0 until savedRows.length()).map { savedRows.getJSONObject(it) }
        if (tree != null) note("保存先: ${Saf.label(tree)}")
        if (treeProblem.isNotBlank()) addBlock(label(treeProblem, 13f, cBad), 6)
        note("合計 ${if (rows.isEmpty()) "0 MB" else formatSize(rows.sumOf { it.optLong("size") })}" + (if (tree == null) " ／ スマホの空き ${formatSize(recordingsDir.usableSpace)}" else ""))
        if (rows.isEmpty()) note("録画はありません。")
        else {
            val all = primaryButton("すべてPCへ送る") { sendToPc(rows) }
            setEnabledLook(all, !busy)
            addBlock(all, 8)
            val sentOnes = rows.filter { it.optBoolean("pc_sent") }
            if (sentOnes.isNotEmpty()) {
                val clean = secondaryButton("送信済みの ${sentOnes.size} 件を削除") { confirmDelete(sentOnes) }
                setEnabledLook(clean, !busy)
                addBlock(clean, 8)
            }
        }
        for (i in 0 until savedRows.length()) {
            val item = savedRows.getJSONObject(i)
            addBlock(card().apply {
                val top = LinearLayout(this@MainActivity).apply { orientation = LinearLayout.HORIZONTAL; gravity = Gravity.CENTER_VERTICAL }
                top.addView(label(item.optString("title"), 15f, cText, true), LinearLayout.LayoutParams(0, -2, 1f))
                if (item.optBoolean("pc_sent")) top.addView(chip("PC送信済み", cGood), LinearLayout.LayoutParams(-2, -2).apply { leftMargin = dp(8) })
                addView(top)
                addView(label("${shortDate(item.optString("date"))}  ${formatSize(item.optLong("size"))}", 12f, cSub))
                addView(label(item.optString("name"), 11f, cSub))
                val send = secondaryButton("PCへ送る") { sendToPc(listOf(item)) }
                setEnabledLook(send, !busy)
                // 選んだ保存先フォルダにある録画は、もう見える場所にあるので「書き出す」は出さない
                val inFolder = item.optString("uri").isNotEmpty()
                addView(if (inFolder) buttonRow(send) else buttonRow(send, secondaryButton("端末へ書き出す") { exportFile(File(item.optString("path")), "video/mp2t", item.optString("name")) }),
                    LinearLayout.LayoutParams(-1, -2).apply { topMargin = dp(10) })
                if (!busy) addView(TextView(this@MainActivity).apply {
                    text = if (inFolder) "保存先フォルダから削除" else "スマホから削除"; textSize = 12f; setTextColor(cBad); setPadding(0, dp(10), dp(12), dp(2))
                    setOnClickListener { confirmDelete(listOf(item)) }
                })
            }, 8)
        }
        heading("PCへ送った記録（${sentRows.length()} 件）")
        note("スマホには残っていない録画です。")
        for (i in 0 until sentRows.length()) {
            val item = sentRows.getJSONObject(i)
            addBlock(card().apply {
                addView(label(item.optString("title"), 15f, cText, true))
                addView(label("${shortDate(item.optString("date"))}  ${formatSize(item.optLong("size"))}", 12f, cSub))
                addView(label("PC送信: ${item.optString("pc_time")}", 12f, cGood))
            }, 8)
        }
        addBlock(secondaryButton("一覧をCSVで書き出す（送信済みも含む）") { exportCsv() }, 14)
        if (!busy && tab == "saved") setStatus(TransferState.summary ?: "スマホに ${savedRows.length()} 件 / PC送信の記録 ${sentRows.length()} 件")
    }

    private fun confirmDelete(items: List<JSONObject>) {
        if (TransferState.active.get() || items.isEmpty()) return
        val unsent = items.count { !it.optBoolean("pc_sent") }
        val what = if (items.size == 1) "「${items[0].optString("title")}」" else "${items.size} 件"
        AlertDialog.Builder(this)
            .setTitle("削除しますか？")
            .setMessage("$what（合計 ${formatSize(items.sumOf { it.optLong("size") })}）を削除します。元には戻せません。" +
                (if (unsent > 0) "\n\nこのうち ${unsent} 件は、PCへ送った記録がありません。" else "\n\nPCへ送った記録のある録画です。"))
            .setPositiveButton("削除する") { _, _ ->
                val paths = JSONArray(); items.filter { it.optString("uri").isEmpty() }.forEach { paths.put(it.optString("path")) }
                val inFolder = items.filter { it.optString("uri").isNotEmpty() }
                val infoDocs = HashMap(safDocs)
                val resolver = applicationContext.contentResolver
                TransferState.quick.execute {
                    var deleted = 0; var freed = 0L
                    for (item in inFolder) {
                        if (Saf.delete(resolver, Uri.parse(item.optString("uri")))) {
                            deleted++; freed += item.optLong("size")
                            infoDocs[item.optString("name") + ".diga.json"]?.let { Saf.delete(resolver, Uri.parse(it)) }
                        }
                    }
                    try {
                        if (paths.length() > 0) {
                            val r = JSONObject(python.getModule("android_api").callAttr("delete_saved", dataDir.absolutePath, recordingsDir.absolutePath, paths.toString()).toString())
                            deleted += r.optInt("deleted"); freed += r.optLong("freed")
                        }
                    } catch (_: Throwable) {}
                    val count = deleted; val bytes = freed
                    main.post {
                        TransferState.summary = null
                        setStatus(if (count == items.size) "${count} 件を削除しました（${formatSize(bytes)} 空きました）"
                                  else "${items.size} 件のうち ${count} 件を削除しました。残りは削除できませんでした")
                        if (TransferState.current === this && tab == "saved") showTab("saved")
                    }
                }
            }
            .setNegativeButton("やめる", null)
            .show()
    }

    private fun sendToPc(items: List<JSONObject>) {
        if (TransferState.active.get()) { setStatus("ほかの処理が実行中です"); return }
        val host = prefs().getString("host", "") ?: ""
        val port = prefs().getString("port", "8765") ?: "8765"
        val token = prefs().getString("token", "") ?: ""
        if (host.isBlank() || token.isBlank()) { setStatus("先に「設定」でPCのアドレスと合言葉を入力してください"); return }
        if (items.isEmpty()) return
        val app = applicationContext
        val dataPath = dataDir.absolutePath
        val py = python
        val resolver = applicationContext.contentResolver
        val infoDocs = HashMap(safDocs)
        TransferState.begin(app, dataDir, "送信", true, "PCへ送信を始めます（${items.size} 件）")
        window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        showProgress(); showTab("saved")
        TransferState.worker.execute {
            var sent = 0; var already = 0; var stopped = false
            val failed = ArrayList<String>()
            for ((idx, item) in items.withIndex()) {
                if (TransferState.cancelRequested.get()) { stopped = true; break }
                main.post {
                    TransferState.headline = "PCへ送信中 ${idx + 1}/${items.size}: ${item.optString("title")}"
                    TransferState.progressText = "準備しています…"; TransferState.progressPercent = -1
                    TransferState.current?.showProgress()
                }
                try {
                    val raw = if (item.optString("uri").isNotEmpty()) {
                        val name = item.optString("name")
                        val readFd = try { Saf.fd(resolver, Uri.parse(item.optString("uri")), "r") }
                            catch (t: Throwable) { throw IllegalStateException("保存先フォルダの録画を開けません。外付けHDDなどが接続されているか確認してください") }
                        val info = infoDocs["$name.diga.json"]?.let { Saf.readText(resolver, Uri.parse(it)) } ?: ""
                        py.getModule("android_api").callAttr("pc_send", dataPath, host, port, token, "", readFd, name, info).toString()
                    } else py.getModule("android_api").callAttr("pc_send", dataPath, host, port, token, item.optString("path")).toString()
                    val r = JSONObject(raw)
                    if (r.optBoolean("ok")) { if (r.optBoolean("already")) already++ else sent++ }
                    else if (r.optBoolean("cancelled")) stopped = true
                    else failed.add("${item.optString("title")}: ${r.optJSONObject("error")?.optString("message")}")
                } catch (t: Throwable) { failed.add("${item.optString("title")}: ${t.message}") }
                if (stopped) break
            }
            val summary = (if (stopped) "中断しました。" else "送信が終わりました。") + "送信 ${sent} 件 / 送信済みだった ${already} 件 / 失敗 ${failed.size} 件"
            val lines = ArrayList<String>()
            if (stopped) lines.add("中断しました。もう一度送ると、続きから送ります。")
            if (failed.isNotEmpty()) lines.add("送れなかった録画:\n" + failed.joinToString("\n"))
            main.post { TransferState.end(app, if (stopped) "送信を中断しました" else "送信が終わりました", summary, if (lines.isEmpty()) null else lines.joinToString("\n\n")) }
        }
    }

    // ---------------------------------------------------------------- 設定

    private fun renderSettings() {
        heading("鍵")
        addBlock(card().apply {
            addView(label(if (hasCredentials()) "読み込み済みです" else "まだ読み込まれていません", 14f, if (hasCredentials()) cGood else cBad, true))
            addView(label("credentials.env を選びます。鍵はアプリ内だけに保存され、画面やログには出ません。", 12f, cSub).apply { setPadding(0, dp(4), 0, dp(10)) })
            addView(secondaryButton(if (hasCredentials()) "鍵を読み込み直す" else "鍵を読み込む") { openCredentials() })
        }, 8)

        heading("スマホ側の保存先")
        val chosen = treeUri()
        addBlock(card().apply {
            addView(label(if (chosen != null) Saf.label(chosen) else "アプリ内", 14f, cText, true))
            addView(label(if (chosen != null) "選んだフォルダへ直接保存します。アプリをアンインストールしても録画は残ります。"
                          else "アプリをアンインストールすると、録画も一緒に消えます。残したい場合は保存先フォルダを選んでください。本体のフォルダ、SDカード、USBでつないだ外付けHDDを選べます。",
                12f, if (chosen != null) cSub else cWarn).apply { setPadding(0, dp(4), 0, dp(10)) })
            addView(secondaryButton(if (chosen != null) "保存先フォルダを変える" else "保存先フォルダを選ぶ") {
                try {
                    startActivityForResult(Intent(Intent.ACTION_OPEN_DOCUMENT_TREE).addFlags(
                        Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_GRANT_WRITE_URI_PERMISSION or Intent.FLAG_GRANT_PERSISTABLE_URI_PERMISSION), OPEN_TREE)
                } catch (t: Throwable) { setStatus("フォルダの選択画面を開けません: ${t.message}") }
            })
            if (chosen != null) addView(secondaryButton("アプリ内の保存に戻す") {
                prefs().edit().remove("tree_uri").apply()
                savedLoaded = false; setStatus("保存先をアプリ内に戻しました。選んでいたフォルダの録画はそのまま残ります。")
                renderPage("saved"); showTab("settings")
            }, LinearLayout.LayoutParams(-1, -2).apply { topMargin = dp(8) })
        }, 8)

        heading("取得方法")
        val deleteBox = CheckBox(this).apply {
            text = "PCで一致を確認できたらスマホから削除する"; textSize = 14f; isChecked = deleteAfterSend
            buttonTintList = ColorStateList.valueOf(cPrimary)
            visibility = if (saveMode == 1) View.VISIBLE else View.GONE
            setOnCheckedChangeListener { _, checked -> deleteAfterSend = checked; prefs().edit().putBoolean("delete_after_send", checked).apply() }
        }
        addBlock(card().apply {
            val group = RadioGroup(this@MainActivity)
            val ids = ArrayList<Int>()
            saveModeTitles.forEachIndexed { i, title ->
                val id = View.generateViewId(); ids.add(id)
                group.addView(RadioButton(this@MainActivity).apply {
                    this.id = id; text = title; textSize = 15f; buttonTintList = ColorStateList.valueOf(cPrimary)
                })
                group.addView(label(saveModeNotes[i], 12f, cSub).apply { setPadding(dp(32), 0, 0, dp(8)) })
            }
            group.check(ids[saveMode])
            group.setOnCheckedChangeListener { _, checkedId ->
                val position = ids.indexOf(checkedId)
                if (position >= 0) {
                    saveMode = position; prefs().edit().putInt("save_mode", position).apply()
                    deleteBox.visibility = if (position == 1) View.VISIBLE else View.GONE
                }
            }
            addView(group)
            addView(deleteBox)
            addView(CheckBox(this@MainActivity).apply {
                text = "番組情報を .diga.json に保存する"; textSize = 14f; isChecked = writeSidecar
                buttonTintList = ColorStateList.valueOf(cPrimary)
                setOnCheckedChangeListener { _, checked -> writeSidecar = checked; prefs().edit().putBoolean("write_sidecar", checked).apply() }
            })
        }, 8)

        heading("送り先のPC")
        fun field(hint: String, value: String, type: Int) = EditText(this).apply {
            this.hint = hint; setText(value); inputType = type; setSingleLine(true); textSize = 15f
        }
        val host = field("例: 100.101.102.103", prefs().getString("host", "") ?: "", InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_URI)
        val port = field("8765", prefs().getString("port", "8765") ?: "8765", InputType.TYPE_CLASS_NUMBER)
        val token = field("PC受信ソフトに出ている合言葉", prefs().getString("token", "") ?: "", InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_VISIBLE_PASSWORD)
        val result = label("", 13f, cSub).apply { visibility = View.GONE; setPadding(0, dp(10), 0, 0) }
        fun store() {
            prefs().edit().putString("host", host.text.toString().trim()).putString("port", port.text.toString().trim())
                .putString("token", token.text.toString().trim()).apply()
        }
        fun show(text: String, color: Int) { result.text = text; result.setTextColor(color); result.visibility = View.VISIBLE }
        addBlock(card().apply {
            addView(label("PCで「録画便 PC受信」（diga_pc_receiver.pyw）を起動し、その画面の3つを入力します。スマホとPCの両方でTailscaleを接続しておきます。", 12f, cSub).apply { setPadding(0, 0, 0, dp(8)) })
            addView(primaryButton("QRコードで設定") { scanPcQr() }, LinearLayout.LayoutParams(-1, -2).apply { bottomMargin = dp(10) })
            addView(label("PC受信ソフトの「QRコードを表示」を読み取ると、下の3つが自動で入ります。手で入力してもかまいません。", 12f, cSub).apply { setPadding(0, 0, 0, dp(8)) })
            addView(label("PCのアドレス", 12f, cSub)); addView(host)
            addView(label("ポート", 12f, cSub)); addView(port)
            addView(label("合言葉", 12f, cSub)); addView(token)
            addView(buttonRow(
                secondaryButton("保存") { store(); show("保存しました。", cGood) },
                primaryButton("保存して接続テスト") {
                    store(); show("PCに接続しています…", cSub)
                    runPython("pc_ping", dataDir.absolutePath, host.text.toString().trim(), port.text.toString().trim(), token.text.toString().trim()) { raw ->
                        val r = JSONObject(raw)
                        if (!r.optBoolean("ok")) show(r.optJSONObject("error")?.optString("message") ?: raw, cBad)
                        else if (!r.optBoolean("folder_ok")) show("PCには接続できましたが、保存先フォルダが見つかりません。外付けHDDの接続か、PC受信ソフトの保存先を確認してください。\n保存先: ${r.optString("folder")}", cWarn)
                        else show("PCに接続できました。\n保存先: ${r.optString("folder")}\n空き容量: ${formatSize(r.optLong("free"))}" +
                            (if (r.optString("version").isNotEmpty()) "\nPC受信ソフトの版: ${r.optString("version")}" else ""), cGood)
                    }
                }
            ), LinearLayout.LayoutParams(-1, -2).apply { topMargin = dp(10) })
            addView(result)
        }, 8)

        heading("アプリの更新")
        addBlock(card().apply {
            addView(label("現在の版: ${currentVersion()}", 14f, cText, true))
            if (updateMessage.isNotBlank()) addView(label(updateMessage, 13f, if (updateInfo != null) cGood else cSub).apply { setPadding(0, dp(4), 0, 0); setTextIsSelectable(true) })
            val info = updateInfo
            if (info != null) {
                addView(primaryButton("ダウンロードしてインストール") { downloadUpdate(info) }, LinearLayout.LayoutParams(-1, -2).apply { topMargin = dp(10) })
                addView(secondaryButton("ブラウザでリリースページを開く") {
                    try { startActivity(Intent(Intent.ACTION_VIEW, Uri.parse(info.optString("page")))) } catch (t: Throwable) { setStatus("ブラウザを開けません: ${t.message}") }
                }, LinearLayout.LayoutParams(-1, -2).apply { topMargin = dp(8) })
            }
            addView(secondaryButton("アップデートを確認") { checkUpdate() }, LinearLayout.LayoutParams(-1, -2).apply { topMargin = dp(10) })
        }, 8)

        heading("その他")
        addBlock(buttonRow(
            secondaryButton("ログを書き出す") { exportLogs() },
            secondaryButton("一覧をCSVで書き出す") { exportCsv() }
        ), 8)
    }

    // ---------------------------------------------------------------- アプリの更新(GitHub Releases)

    private fun currentVersion(): String = try { packageManager.getPackageInfo(packageName, 0).versionName ?: "?" } catch (_: Throwable) { "?" }

    private fun versionNumbers(text: String): List<Int> = Regex("\\d+").findAll(text).map { it.value.toIntOrNull() ?: 0 }.take(3).toList()

    private fun isNewer(candidate: String, current: String): Boolean {
        val a = versionNumbers(candidate); val b = versionNumbers(current)
        for (i in 0 until 3) {
            val x = a.getOrElse(i) { 0 }; val y = b.getOrElse(i) { 0 }
            if (x != y) return x > y
        }
        return false
    }

    private fun checkUpdate() {
        updateInfo = null; updateMessage = "確認しています…"
        if (tab == "settings") showTab("settings")
        TransferState.quick.execute {
            var info: JSONObject? = null
            val message = try {
                val conn = URL(updateApi).openConnection() as HttpURLConnection
                conn.connectTimeout = 15000; conn.readTimeout = 15000
                conn.setRequestProperty("Accept", "application/vnd.github+json")
                conn.setRequestProperty("User-Agent", "Rokuga-Bin")
                try {
                    val code = conn.responseCode
                    if (code == 404) "まだ公開されている版がありません。"
                    else if (code != 200) "確認できませんでした（GitHubの応答: $code）。"
                    else {
                        val release = JSONObject(conn.inputStream.bufferedReader(Charsets.UTF_8).use { it.readText() })
                        val tag = release.optString("tag_name")
                        var apkUrl = ""; var apkSize = 0L
                        val assets = release.optJSONArray("assets") ?: JSONArray()
                        for (i in 0 until assets.length()) {
                            val asset = assets.getJSONObject(i)
                            if (asset.optString("name").endsWith(".apk")) { apkUrl = asset.optString("browser_download_url"); apkSize = asset.optLong("size") }
                        }
                        if (!isNewer(tag, currentVersion())) "最新の版です（公開中の最新: $tag）。"
                        else if (apkUrl.isBlank()) "新しい版 $tag がありますが、APKが添付されていません。"
                        else {
                            info = JSONObject().put("tag", tag).put("url", apkUrl).put("size", apkSize).put("page", release.optString("html_url"))
                            "新しい版 $tag があります（${formatSize(apkSize)}）。"
                        }
                    }
                } finally { conn.disconnect() }
            } catch (t: Throwable) { "確認できませんでした。インターネットに接続されているか確認してください（${t.javaClass.simpleName}）。" }
            val found = info
            main.post { updateInfo = found; updateMessage = message; if (tab == "settings") showTab("settings") }
        }
    }

    private fun downloadUpdate(info: JSONObject) {
        if (TransferState.active.get()) { setStatus("取得・送信が終わってから更新してください"); return }
        setStatus("更新をダウンロードしています…")
        TransferState.io.execute {
            try {
                val target = File(cacheDir, "update.apk")
                val conn = URL(info.optString("url")).openConnection() as HttpURLConnection
                conn.connectTimeout = 15000; conn.readTimeout = 30000
                conn.setRequestProperty("User-Agent", "Rokuga-Bin")
                try {
                    if (conn.responseCode != 200) throw RuntimeException("ダウンロードできませんでした（応答: ${conn.responseCode}）")
                    val total = if (conn.contentLengthLong > 0) conn.contentLengthLong else info.optLong("size")
                    var done = 0L; var lastShown = 0L
                    conn.inputStream.use { input -> target.outputStream().use { out ->
                        val buffer = ByteArray(256 * 1024)
                        while (true) {
                            val n = input.read(buffer); if (n < 0) break
                            out.write(buffer, 0, n); done += n
                            val now = System.currentTimeMillis()
                            if (now - lastShown > 500) { lastShown = now; val pct = if (total > 0) " ${(done * 100 / total)}%" else ""; main.post { setStatus("更新をダウンロードしています…$pct") } }
                        }
                    } }
                } finally { conn.disconnect() }
                main.post { setStatus("インストールの確認画面を開きます…") }
                val installer = packageManager.packageInstaller
                val sessionId = installer.createSession(PackageInstaller.SessionParams(PackageInstaller.SessionParams.MODE_FULL_INSTALL))
                installer.openSession(sessionId).use { session ->
                    session.openWrite("base.apk", 0, target.length()).use { out ->
                        target.inputStream().use { it.copyTo(out) }
                        session.fsync(out)
                    }
                    val intent = Intent(this, MainActivity::class.java).setAction(installAction).addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP)
                    val flags = PendingIntent.FLAG_UPDATE_CURRENT or (if (Build.VERSION.SDK_INT >= 31) PendingIntent.FLAG_MUTABLE else 0)
                    session.commit(PendingIntent.getActivity(this, 77, intent, flags).intentSender)
                }
            } catch (t: Throwable) {
                main.post { setStatus("更新に失敗しました: ${t.message ?: t.javaClass.simpleName}。「ブラウザでリリースページを開く」からも入れられます。") }
            }
        }
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        if (intent.action != installAction) return
        when (val result = intent.getIntExtra(PackageInstaller.EXTRA_STATUS, PackageInstaller.STATUS_FAILURE)) {
            PackageInstaller.STATUS_PENDING_USER_ACTION -> {
                @Suppress("DEPRECATION")
                val confirm = intent.getParcelableExtra<Intent>(Intent.EXTRA_INTENT)
                try { if (confirm != null) startActivity(confirm) } catch (t: Throwable) { setStatus("インストール画面を開けません: ${t.message}") }
            }
            PackageInstaller.STATUS_SUCCESS -> setStatus("更新しました。")
            PackageInstaller.STATUS_FAILURE_ABORTED -> setStatus("更新を取りやめました。")
            else -> setStatus("更新に失敗しました（${intent.getStringExtra(PackageInstaller.EXTRA_STATUS_MESSAGE) ?: result}）。今の版と署名が違う場合は、一度アンインストールしてから入れ直してください。")
        }
    }

    // ---------------------------------------------------------------- QRコードで送り先のPCを設定

    /** PC受信ソフトが表示するQRコードを読み取る(読み取りの画面はGoogle Play開発者サービスが出す。カメラの権限は不要)。 */
    private fun scanPcQr() {
        try {
            val options = GmsBarcodeScannerOptions.Builder().setBarcodeFormats(Barcode.FORMAT_QR_CODE).build()
            GmsBarcodeScanning.getClient(this, options).startScan()
                .addOnSuccessListener { code -> applyPcQr(code.rawValue ?: "") }
                .addOnCanceledListener { setStatus("QRコードの読み取りをやめました。") }
                .addOnFailureListener { e ->
                    setStatus("QRコードを読み取れませんでした（${e.javaClass.simpleName}）。初回は読み取り機能の準備に少し時間がかかることがあります。うまくいかないときは、手で入力してください。")
                }
        } catch (t: Throwable) {
            setStatus("QRコードの読み取りを始められませんでした（${t.javaClass.simpleName}）。手で入力してください。")
        }
    }

    /** 読み取った内容を確かめて設定に入れ、そのまま接続テストまで行う。 */
    private fun applyPcQr(text: String) {
        val uri = try { Uri.parse(text.trim()) } catch (_: Throwable) { null }
        if (uri == null || uri.scheme != "rokugabin" || uri.host != "pc") {
            setStatus("録画便のQRコードではありませんでした。PC受信ソフトの「QRコードを表示」で出したものを読み取ってください。")
            return
        }
        val host = (uri.getQueryParameter("h") ?: "").trim()
        val port = (uri.getQueryParameter("p") ?: "").trim()
        val token = (uri.getQueryParameter("t") ?: "").trim()
        val portNumber = port.toIntOrNull()
        if (host.isEmpty() || host.length > 200 || token.isEmpty() || token.length > 200 || portNumber == null || portNumber !in 1..65535) {
            setStatus("QRコードの内容が正しくありませんでした。PC受信ソフトでQRコードを出し直してください。")
            return
        }
        prefs().edit().putString("host", host).putString("port", port).putString("token", token).apply()
        setStatus("QRコードから設定しました。PCに接続できるか確かめています…")
        if (tab == "settings") showTab("settings")
        runPython("pc_ping", dataDir.absolutePath, host, port, token) { raw ->
            val r = JSONObject(raw)
            setStatus(when {
                !r.optBoolean("ok") -> "設定は入りましたが、PCに接続できませんでした: ${errorText(r)}"
                !r.optBoolean("folder_ok") -> "PCに接続できました。ただし、PC側の保存先フォルダが見つかりません。PC受信ソフトの保存先を確認してください。"
                else -> "PCに接続できました。保存先: ${r.optString("folder")}（空き ${formatSize(r.optLong("free"))}）"
            })
            startPcPolling()
        }
    }

    // ---------------------------------------------------------------- 読み込み・書き出し

    private fun openCredentials() {
        startActivityForResult(Intent(Intent.ACTION_OPEN_DOCUMENT).apply { addCategory(Intent.CATEGORY_OPENABLE); type = "*/*" }, OPEN_CREDENTIALS)
    }

    @Deprecated("Deprecated in Android API; result API kept for broad device compatibility")
    override fun onActivityResult(requestCode: Int, resultCode: Int, data: Intent?) {
        super.onActivityResult(requestCode, resultCode, data)
        if (resultCode != RESULT_OK || data?.data == null) return
        val uri = data.data!!
        if (requestCode == OPEN_CREDENTIALS) {
            try {
                // 間違って大きなファイルを選んでも読み込みすぎないよう、上限つきで読む
                val buffer = ByteArray(64 * 1024 + 1); var n = 0
                contentResolver.openInputStream(uri)!!.use { input ->
                    while (n < buffer.size) { val r = input.read(buffer, n, buffer.size - n); if (r < 0) break; n += r }
                }
                if (n > 64 * 1024) { setStatus("ファイルが大きすぎます。credentials.env を選んでください。今の鍵はそのままです。"); return }
                val text = String(buffer, 0, n, Charsets.UTF_8)
                setStatus("鍵を確認しています…")
                // 形式と、証明書と秘密鍵が対になっているかを確かめてから入れ替える。だめなら今の鍵は残る
                runPython("import_credentials", dataDir.absolutePath, text) { raw ->
                    val r = JSONObject(raw)
                    if (r.optBoolean("ok")) setStatus("鍵を読み込みました。")
                    else setStatus((r.optJSONObject("error")?.optString("message") ?: "鍵を読み込めませんでした") +
                        (if (r.optBoolean("kept_existing")) "。今までの鍵はそのまま残っています。" else "。"))
                    if (tab == "settings") showTab("settings")
                }
            } catch (t: Throwable) { setStatus("鍵のファイルを開けませんでした（${t.javaClass.simpleName}）") }
        } else if (requestCode == OPEN_TREE) {
            try {
                contentResolver.takePersistableUriPermission(uri, Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_GRANT_WRITE_URI_PERMISSION)
                // 本当に書けるか、小さなファイルを作って消して確かめる
                val probe = Saf.create(contentResolver, uri, "rokuga-bin-check.tmp")
                Saf.delete(contentResolver, probe)
                prefs().edit().putString("tree_uri", uri.toString()).apply()
                savedLoaded = false
                setStatus("保存先を「${Saf.label(uri)}」にしました。")
            } catch (t: Throwable) {
                setStatus("このフォルダには書き込めませんでした。別のフォルダを選んでください（${t.javaClass.simpleName}）")
            }
            renderPage("saved"); renderPage("queue")
            if (tab == "settings") showTab("settings")
        } else if (requestCode == CREATE_EXPORT) {
            val file = pendingExport ?: return
            pendingExport = null
            setStatus("書き出しています…")
            TransferState.io.execute {
                val message = try {
                    contentResolver.openOutputStream(uri, "w")!!.use { out -> file.inputStream().use { it.copyTo(out) } }
                    "書き出しました: ${file.name}"
                } catch (t: Throwable) { "書き出し失敗: ${t.message}" }
                main.post { setStatus(message) }
            }
        }
    }

    private fun exportFile(file: File, mime: String, name: String) {
        if (!file.isFile) { setStatus("ファイルが見つかりません: ${file.name}"); return }
        pendingExport = file
        startActivityForResult(Intent(Intent.ACTION_CREATE_DOCUMENT).apply {
            addCategory(Intent.CATEGORY_OPENABLE); type = mime; putExtra(Intent.EXTRA_TITLE, name)
        }, CREATE_EXPORT)
    }

    private fun exportCsv() {
        runPython("export_csv", dataDir.absolutePath, recordingsDir.absolutePath, File(cacheDir, "diga_saved.csv").absolutePath, lastListing) { raw ->
            val r = JSONObject(raw)
            if (!r.optBoolean("ok")) { showError(r); return@runPython }
            exportFile(File(r.optString("path")), "text/csv", "diga_saved.csv")
        }
    }

    private fun exportLogs() {
        runPython("log_path", dataDir.absolutePath) { path ->
            exportFile(File(path.trim().trim('"')), "text/plain", "diga-mobile.log")
        }
    }
}
