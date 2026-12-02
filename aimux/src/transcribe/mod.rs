mod stream_transcribe;

pub use stream_transcribe::stream_transcribe;

use crate::observation::{CallInput, CallOutcome, OperationKind, enter_operation};
use crate::operation::OperationSettings;
use crate::util::download::create_download;
use crate::util::{retry, timeout};
use aimux_provider::error::AiMuxError;
use aimux_provider::transcription_model::{
    AudioInput, TranscriptionCallOptions, TranscriptionModel, TranscriptionResult,
};
use aimux_provider_utils::ExchangePhase;

/// User-facing non-streaming transcription with Core-owned retry and timeout.
///
/// An [`AudioInput::Url`] is downloaded first, once, with
/// [`TranscriptionCallOptions::download`] (AI SDK `transcribe`,
/// `transcribe.ts:192-199`); the download counts against the operation
/// timeout and observes the abort signal.
///
/// # Errors
///
/// Returns the download failure, the provider failure, retry exhaustion,
/// timeout, or caller abort.
pub async fn transcribe(
    model: &dyn TranscriptionModel,
    mut options: TranscriptionCallOptions,
) -> Result<TranscriptionResult, AiMuxError> {
    let settings = OperationSettings {
        max_retries: options.max_retries,
        timeout: options.timeout,
        session_id: None,
    };
    let active = enter_operation(
        OperationKind::Transcription,
        model.provider(),
        model.model_id(),
        &settings,
    );
    let result = async {
        let op_timeout = timeout::OperationTimeout::new(options.timeout.unwrap_or_default())?;
        let abort_signal = options.abort_signal.clone();
        let retries = retry::prepare_retries(options.max_retries, abort_signal.clone());
        let operation = async {
            if let AudioInput::Url(url) = &options.audio {
                let download = options
                    .download
                    .clone()
                    .unwrap_or_else(|| create_download(None));
                let file = active
                    .run_phase(
                        ExchangePhase::Prepare,
                        download.download(url, abort_signal.as_ref()),
                    )
                    .await?;
                options.audio = AudioInput::Binary(file.data);
                if let Some(media_type) = file.media_type {
                    options.media_type = media_type;
                }
            }
            active.emit_input(CallInput::Transcription { options: &options });
            active
                .run_scoped(retries.retry(|| model.do_generate(&options)))
                .await
        };
        timeout::run(operation, abort_signal.as_ref(), op_timeout).await
    }
    .await;
    active.finish_result(&result, |result| CallOutcome::Transcription { result });
    result
}

#[cfg(test)]
mod tests;
