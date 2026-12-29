/**
 * S3 Browser — просмотр и скачивание файлов из S3 хранилища
 * Запуск: npm start (порт 7777)
 */

const express = require('express');
const cors = require('cors');
const path = require('path');
const fs = require('fs');
const mime = require('mime-types');

const { S3Client, ListObjectsV2Command, GetObjectCommand } = require('@aws-sdk/client-s3');

// Секреты лежат в /opt/s3-browser/.env (chmod 600) и не попадают в git.
function loadEnvFile(file) {
    try {
        if (!fs.existsSync(file)) return;
        for (const line of fs.readFileSync(file, 'utf8').split('\n')) {
            const m = line.match(/^\s*([A-Z0-9_]+)\s*=\s*(.*?)\s*$/);
            if (m && !process.env[m[1]]) process.env[m[1]] = m[2].replace(/^["']|["']$/g, '');
        }
    } catch (err) {
        console.error('Не удалось прочитать .env:', err.message);
    }
}
loadEnvFile(path.join(__dirname, '.env'));

function requireEnv(name) {
    const v = process.env[name];
    if (!v) { console.error('Не задана переменная окружения: ' + name); process.exit(1); }
    return v;
}

const app = express();
const PORT = process.env.PORT || 7777;

// ============ S3 Configuration ============
const S3_CONFIG = {
    endpoint: requireEnv('S3_ENDPOINT'),
    region: process.env.S3_REGION || 'us-east-1',
    credentials: {
        accessKeyId: process.env.S3_ACCESS_KEY_ID,
        secretAccessKey: process.env.S3_SECRET_ACCESS_KEY,
    },
    forcePathStyle: true,
    bucket: requireEnv('S3_BUCKET'),
    prefix: 'book/',
};

if (!S3_CONFIG.credentials.accessKeyId || !S3_CONFIG.credentials.secretAccessKey) {
    console.error('ОШИБКА: не заданы S3_ACCESS_KEY_ID / S3_SECRET_ACCESS_KEY (ожидаются в /opt/s3-browser/.env)');
}

const s3 = new S3Client(S3_CONFIG);

// Разрешённые корни просмотра (чтобы нельзя было запросить произвольный префикс)
const ALLOWED_PREFIXES = ['book/', 'download/'];

function resolvePrefix(raw) {
    const p = typeof raw === 'string' ? raw : '';
    for (const allowed of ALLOWED_PREFIXES) {
        if (p === allowed.slice(0, -1) || p === allowed || p.startsWith(allowed)) {
            return p === allowed.slice(0, -1) ? allowed : p;
        }
    }
    return S3_CONFIG.prefix;
}

// ============ Middleware ============
app.use(cors());
app.use(express.static(path.join(__dirname, 'public')));

// ============ Helpers ============
// В HTTP-заголовке допустим только ASCII, а все книги Zeus названы по-русски.
// Раньше имя подставлялось в Content-Disposition как есть, и Node падал с
// ERR_INVALID_CHAR — скачивание любой русской книги отдавало 500. Теперь в
// filename идёт ASCII-заглушка, а настоящее имя передаётся в filename* по
// RFC 5987 (им пользуются все браузеры).
function contentDisposition(disposition, filePath) {
    const fileName = path.basename(filePath);
    const asciiName = fileName.replace(/[^\x20-\x7E]/g, '_').replace(/["\\]/g, '_') || 'file';
    return `${disposition}; filename="${asciiName}"; filename*=UTF-8''${encodeURIComponent(fileName)}`;
}

function formatFileSize(bytes) {
    if (!bytes) return '—';
    const sizes = ['B', 'KB', 'MB', 'GB'];
    const i = Math.floor(Math.log(bytes) / Math.log(1024));
    const val = bytes / Math.pow(1024, i);
    return val.toFixed(i > 0 ? 1 : 0) + ' ' + sizes[i];
}

function formatDate(dateStr) {
    if (!dateStr) return '—';
    const d = new Date(dateStr);
    return d.toLocaleDateString('ru-RU', {
        day: '2-digit', month: '2-digit', year: 'numeric',
        hour: '2-digit', minute: '2-digit',
    });
}

function getFileIcon(key) {
    const ext = path.extname(key).toLowerCase();
    const name = path.basename(key).toLowerCase();

    if (ext === '.pdf') return '📄';
    if (ext === '.epub') return '📖';
    if (ext === '.fb2') return '📘';
    if (ext === '.djvu') return '📗';
    if (ext === '.doc' || ext === '.docx') return '📝';
    if (ext === '.jpg' || ext === '.jpeg' || ext === '.png' || ext === '.gif') return '🖼️';
    if (ext === '.zip' || ext === '.rar' || ext === '.7z') return '📦';
    if (ext === '.mp3' || ext === '.wav') return '🎵';
    if (ext === '.mp4' || ext === '.avi') return '🎬';
    if (ext === '.txt') return '📃';
    if (ext === '.json') return '📋';
    if (ext === '.html' || ext === '.htm') return '🌐';
    return '📄';
}

// ============ API: List files ============
app.get('/api/files', async (req, res) => {
    try {
        const prefix = resolvePrefix(req.query.prefix);
        const delimiter = '/';

        const command = new ListObjectsV2Command({
            Bucket: S3_CONFIG.bucket,
            Prefix: prefix,
            Delimiter: delimiter,
            MaxKeys: 1000,
        });

        const response = await s3.send(command);

        // Папки (CommonPrefixes)
        const folders = (response.CommonPrefixes || []).map(cp => {
            const folderPath = cp.Prefix;
            const folderName = folderPath.replace(prefix, '').replace(/\/$/, '');
            return {
                name: folderName,
                path: folderPath,
                type: 'folder',
                icon: '📁',
            };
        }).filter(f => f.name); // убираем пустые

        // Файлы (Contents)
        const files = (response.Contents || [])
            .filter(item => item.Key !== prefix) // не показываем саму папку
            .map(item => {
                const fileName = item.Key.replace(prefix, '');
                return {
                    name: fileName,
                    path: item.Key,
                    type: 'file',
                    icon: getFileIcon(item.Key),
                    size: item.Size,
                    sizeFormatted: formatFileSize(item.Size),
                    lastModified: item.LastModified,
                    lastModifiedFormatted: formatDate(item.LastModified),
                    extension: path.extname(fileName).toLowerCase(),
                };
            })
            .filter(f => f.name); // убираем пустые

        // Определяем parent path для навигации
        const currentPath = prefix;
        const isRoot = ALLOWED_PREFIXES.includes(currentPath);
        const parentPrefix = isRoot
            ? null
            : currentPath.split('/').slice(0, -2).join('/') + '/';

        res.json({
            success: true,
            currentPath: prefix,
            parentPath: parentPrefix,
            rootPath: S3_CONFIG.prefix,
            folders,
            files,
        });

    } catch (err) {
        console.error('S3 List error:', err);
        res.status(500).json({
            success: false,
            error: err.message,
        });
    }
});

// ============ API: Download / Preview file ============
app.get('/api/download', async (req, res) => {
    try {
        const filePath = req.query.path;
        if (!filePath) {
            return res.status(400).json({ error: 'Missing path parameter' });
        }

        const command = new GetObjectCommand({
            Bucket: S3_CONFIG.bucket,
            Key: filePath,
        });

        const response = await s3.send(command);

        // Set headers
        const contentType = response.ContentType || mime.lookup(filePath) || 'application/octet-stream';

        res.setHeader('Content-Type', contentType);
        res.setHeader('Content-Disposition', contentDisposition('inline', filePath));
        res.setHeader('Content-Length', response.ContentLength);
        res.setHeader('Cache-Control', 'public, max-age=3600');

        // Stream the file
        response.Body.pipe(res);

    } catch (err) {
        console.error('S3 Download error:', err);
        if (err.name === 'NoSuchKey') {
            res.status(404).json({ error: 'File not found' });
        } else {
            res.status(500).json({ error: err.message });
        }
    }
});

// ============ API: Force download ============
app.get('/api/download/force', async (req, res) => {
    try {
        const filePath = req.query.path;
        if (!filePath) {
            return res.status(400).json({ error: 'Missing path parameter' });
        }

        const command = new GetObjectCommand({
            Bucket: S3_CONFIG.bucket,
            Key: filePath,
        });

        const response = await s3.send(command);
        const contentType = response.ContentType || mime.lookup(filePath) || 'application/octet-stream';

        res.setHeader('Content-Type', contentType);
        res.setHeader('Content-Disposition', contentDisposition('attachment', filePath));
        res.setHeader('Content-Length', response.ContentLength);

        response.Body.pipe(res);

    } catch (err) {
        console.error('S3 Download error:', err);
        res.status(500).json({ error: err.message });
    }
});

// ============ API: Search ============
app.get('/api/search', async (req, res) => {
    try {
        const query = (req.query.q || '').toLowerCase().trim();
        if (!query) {
            return res.json({ success: true, files: [] });
        }

        const prefix = resolvePrefix(req.query.prefix);

        // List all files recursively
        const allFilesCommand = new ListObjectsV2Command({
            Bucket: S3_CONFIG.bucket,
            Prefix: prefix,
            MaxKeys: 2000,
        });

        const response = await s3.send(allFilesCommand);
        const allFiles = (response.Contents || [])
            .filter(item => item.Key !== prefix)
            .map(item => {
                const fileName = item.Key.replace(prefix, '');
                return {
                    name: fileName,
                    path: item.Key,
                    icon: getFileIcon(item.Key),
                    size: item.Size,
                    sizeFormatted: formatFileSize(item.Size),
                    lastModified: item.LastModified,
                    lastModifiedFormatted: formatDate(item.LastModified),
                };
            })
            .filter(f => f.name && f.name.toLowerCase().includes(query));

        res.json({ success: true, files: allFiles });

    } catch (err) {
        res.status(500).json({ success: false, error: err.message });
    }
});

// ============ SPA fallback ============
app.get('*', (req, res) => {
    res.sendFile(path.join(__dirname, 'public', 'index.html'));
});

// ============ Start server ============
app.listen(PORT, () => {
    console.log(`
╔══════════════════════════════════════════════╗
║   📁 S3 Browser is running!                  ║
║                                              ║
║   🌐 http://localhost:${PORT}                ║
║                                              ║
║   Bucket: ${S3_CONFIG.bucket}                ║
║   Prefix: ${S3_CONFIG.prefix}                ║
╚══════════════════════════════════════════════╝
    `);
});
