module.exports = {
    apps: [{
        name: 's3-browser',
        script: 'server.js',
        cwd: '/opt/s3-browser',
        env: { NODE_ENV: 'production', PORT: '7777' },
        instances: 1,
        exec_mode: 'fork',
        max_memory_restart: '300M',
    }],
};
