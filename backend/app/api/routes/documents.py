from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile

from app.agent.service import AgentService
from app.api.dependencies import get_agent_service, get_retriever
from app.models.workflow import IngestResponse
from app.rag.documents import ingest_upload
from app.rag.vector_store import VectorRetriever

router = APIRouter(prefix="/documents", tags=["documents"])


@router.post("/ingest", response_model=IngestResponse)
def ingest_document_route(
    file: UploadFile = File(...),
    workflow_id: str | None = Form(default=None),
    service: AgentService = Depends(get_agent_service),
    retriever: VectorRetriever = Depends(get_retriever),
) -> IngestResponse:
    # Sync route (not async def): everything below is blocking IO (DynamoDB
    # reads, PyMuPDF parsing, embedding HTTP calls, vector inserts), so
    # FastAPI runs it in the threadpool instead of on the event loop — an
    # async def here would freeze status polling for the duration of a
    # large upload.
    workflow = None
    if workflow_id:
        workflow = service.get_workflow(workflow_id)
        if workflow is None:
            raise HTTPException(status_code=404, detail=f"Workflow {workflow_id} not found.")
    filename = file.filename or "upload.txt"
    file_bytes = file.file.read()
    ingested = ingest_upload(file_bytes, filename, workflow_id, retriever)
    if workflow is not None:
        # Re-fetch so a concurrent worker execution is not regressed by
        # saving back a stale copy of the record (execution_state/lock/
        # claim were captured at the initial fetch).
        current = service.get_workflow(workflow_id) or workflow
        documents = list(current.execution_metadata.get("documents", []))
        if filename not in documents:
            documents.append(filename)
        current.execution_metadata["documents"] = documents
        records = list(current.execution_metadata.get("document_records", []))
        records = [
            record
            for record in records
            if isinstance(record, dict) and record.get("name") != filename
        ]
        records.append(
            {
                "name": filename,
                "status": "indexed",
                "chunks": ingested.chunks,
            }
        )
        current.execution_metadata["document_records"] = records
        service.memory.save_workflow(current)
    return IngestResponse(filename=ingested.filename, chunks=ingested.chunks)
