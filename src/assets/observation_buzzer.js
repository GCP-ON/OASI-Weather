(function () {
    let enabled = false;
    let previousColor = null;
    let audioContext = null;

    function colorForStatus(status) {
        return {
            "Boas": "green",
            "Ruins": "red",
            "Perigo": "red",
            "Sem dados": "yellow"
        }[status] || null;
    }

    async function enableAudio() {
        const AudioContext = window.AudioContext || window.webkitAudioContext;
        if (!AudioContext) {
            throw new Error("Áudio não suportado neste navegador.");
        }
        audioContext = audioContext || new AudioContext();
        await audioContext.resume();
        if (audioContext.state !== "running") {
            throw new Error("O navegador bloqueou o áudio.");
        }
    }

    function beep() {
        const oscillator = audioContext.createOscillator();
        const gain = audioContext.createGain();
        const now = audioContext.currentTime;
        oscillator.type = "sine";
        oscillator.frequency.value = 880;
        gain.gain.setValueAtTime(0.15, now);
        gain.gain.exponentialRampToValueAtTime(0.001, now + 0.3);
        oscillator.connect(gain);
        gain.connect(audioContext.destination);
        oscillator.start(now);
        oscillator.stop(now + 0.3);
    }

    window.dash_clientside = window.dash_clientside || {};
    window.dash_clientside.observationBuzzer = {
        update: async function (status) {
            const triggered = window.dash_clientside.callback_context.triggered || [];
            const clicked = triggered.some(item =>
                item.prop_id === "observation-buzzer-toggle.n_clicks"
            );
            const currentColor = colorForStatus(status);
            let feedback = "";

            try {
                if (clicked) {
                    if (enabled) {
                        enabled = false;
                    } else {
                        await enableAudio();
                        enabled = true;
                    }
                } else if (enabled && currentColor && previousColor && currentColor !== previousColor) {
                    if (audioContext.state !== "running") {
                        await enableAudio();
                    }
                    beep();
                }
            } catch (error) {
                enabled = false;
                console.error("Falha no buzzer de observação:", error);
                feedback = "Não foi possível reproduzir o som. Ative o áudio no navegador e tente novamente.";
            }

            previousColor = currentColor;
            return [
                enabled ? "fa-solid fa-volume-high" : "fa-solid fa-volume-xmark",
                enabled ? "true" : "false",
                feedback,
                enabled ? "Alerta sonoro ativado" : "Alerta sonoro desativado"
            ];
        }
    };
}());
