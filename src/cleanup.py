"""Automatic cleanup utility for SurGen pipeline.

Manages temporary files and ensures only final outputs remain.
"""

import shutil
from pathlib import Path
import time
from src.logging_config import get_logger
from src.logging_config import kv

log = get_logger('__name__')


class CleanupManager:
    """Manages cleanup of temporary files during and after pipeline execution."""
    
    # Files to keep in root directory
    KEEP_IN_ROOT = {
        '.env',
        '.env.example',
        '.gitignore',
        'README.md',
        'requirements.txt',
        'surgen.py',
        'thematic_contract.json',  # User input
        'THEMATIC_CONTRACT.json',  # Legacy compatibility input
        'theme_input.json',  # User input
        'paper_candidates.json',  # User review file
        'activate.sh'
    }
    
    # Temporary file patterns to clean
    TEMP_PATTERNS = [
        'extracted_facts*.json',
        'claim_verification*.json',
        'citation_verification*.json',
        'level*_analysis.json',
        'manuscript*.md',
        'figures_output.json',
        'repair_*.json',
        'synthesis_*.json',
        'cluster_*.json',
        'writer_*.json',
        'reflector_*.json',
        'rubric_*.json',
        'verifier_*.json'
    ]
    
    # Diagnostics live under logs/; output/ holds only the final deliverable.
    OUTPUT_DIRS = {
        'temp': 'logs/temp',
        'logs': 'logs'
    }
    
    def __init__(self, root_dir: Path | None = None):
        """Initialize cleanup manager.
        
        Args:
            root_dir: Project root directory (default: current directory)
        """
        self.root_dir = root_dir or Path.cwd()
        self._ensure_output_dirs()
    
    def _ensure_output_dirs(self):
        """Create output directories if they don't exist."""
        (self.root_dir / 'output').mkdir(parents=True, exist_ok=True)
        for dir_path in self.OUTPUT_DIRS.values():
            full_path = self.root_dir / dir_path
            full_path.mkdir(parents=True, exist_ok=True)
    
    def cleanup_root_directory(self, keep_survey: bool = True) -> dict:
        """Clean up temporary files from root directory.
        
        Args:
            keep_survey: Ignored; kept for backward compatibility. The final
                deliverable now lives at ``output/survey.md``.
            
        Returns:
            Dict with cleanup statistics
        """
        stats = {
            'files_moved': 0,
            'files_deleted': 0,
            'bytes_freed': 0
        }
        
        # Get all files in root
        root_files = [f for f in self.root_dir.iterdir() if f.is_file()]
        
        for file_path in root_files:
            filename = file_path.name
            
            # Skip files we want to keep
            if filename in self.KEEP_IN_ROOT:
                continue
            
            # Check if it matches temp patterns
            is_temp = any(
                file_path.match(pattern) 
                for pattern in self.TEMP_PATTERNS
            )
            
            if is_temp:
                file_size = file_path.stat().st_size
                
                # Move to temp directory instead of deleting
                temp_dir = self.root_dir / self.OUTPUT_DIRS['temp']
                dest_path = temp_dir / filename
                
                # Add timestamp if file exists
                if dest_path.exists():
                    timestamp = int(time.time())
                    stem = dest_path.stem
                    suffix = dest_path.suffix
                    dest_path = temp_dir / f"{stem}_{timestamp}{suffix}"
                
                shutil.move(str(file_path), str(dest_path))
                stats['files_moved'] += 1
                stats['bytes_freed'] += file_size
        
        return stats
    
    def cleanup_temp_directory(self, max_age_days: int = 7) -> dict:
        """Clean up old files from temp directory.
        
        Args:
            max_age_days: Delete files older than this many days
            
        Returns:
            Dict with cleanup statistics
        """
        stats = {
            'files_deleted': 0,
            'bytes_freed': 0
        }
        
        temp_dir = self.root_dir / self.OUTPUT_DIRS['temp']
        if not temp_dir.exists():
            return stats
        
        cutoff_time = time.time() - (max_age_days * 86400)
        
        for file_path in temp_dir.iterdir():
            if file_path.is_file():
                if file_path.stat().st_mtime < cutoff_time:
                    file_size = file_path.stat().st_size
                    file_path.unlink()
                    stats['files_deleted'] += 1
                    stats['bytes_freed'] += file_size
        
        return stats
    
    def get_cleanup_report(self) -> str:
        """Generate a report of files that would be cleaned.
        
        Returns:
            Human-readable report string
        """
        report_lines = ["Cleanup Report", "=" * 80, ""]
        
        # Check root directory
        root_files = [f for f in self.root_dir.iterdir() if f.is_file()]
        temp_files = []
        
        for file_path in root_files:
            filename = file_path.name
            if filename in self.KEEP_IN_ROOT:
                continue
            
            is_temp = any(
                file_path.match(pattern) 
                for pattern in self.TEMP_PATTERNS
            )
            
            if is_temp:
                size_mb = file_path.stat().st_size / (1024 * 1024)
                temp_files.append((filename, size_mb))
        
        if temp_files:
            report_lines.append(f"Temporary files in root ({len(temp_files)} files):")
            report_lines.append("-" * 80)
            for filename, size_mb in sorted(temp_files):
                report_lines.append(f"  {filename:<60} {size_mb:>8.2f} MB")
            
            total_mb = sum(size for _, size in temp_files)
            report_lines.append("-" * 80)
            report_lines.append(f"Total: {total_mb:.2f} MB")
        else:
            report_lines.append("✓ No temporary files in root directory")
        
        report_lines.append("")
        return "\n".join(report_lines)


def cleanup_after_run(
    keep_survey: bool = True,
    organize: bool = True,
    run_id: str | None = None,
    root_dir: Path | None = None,
):
    """Clean up after a pipeline run.

    Args:
        keep_survey: Ignored; kept for backward compatibility.
        organize: Remove the legacy root ``SURVEY.md`` duplicate when the final
            deliverable exists at ``output/survey.md``.
        run_id: Optional run identifier (unused; kept for compatibility).
        root_dir: Project root (default: current directory).
    """
    manager = CleanupManager(root_dir=root_dir)

    log.info(kv("cleanup.start"))

    # Clean root directory
    stats = manager.cleanup_root_directory(keep_survey=keep_survey)
    if stats['files_moved'] > 0:
        log.info(
            kv(
                "cleanup.moved",
                files=stats['files_moved'],
                megabytes_freed=round(stats['bytes_freed'] / (1024 * 1024), 2),
            )
        )

    # output/survey.md is the only final deliverable: drop the old root copy.
    if organize:
        legacy = manager.root_dir / 'SURVEY.md'
        final = manager.root_dir / 'output' / 'survey.md'
        if legacy.exists() and final.exists():
            try:
                legacy.unlink()
                log.info(kv("cleanup.removed_legacy_copy", path="SURVEY.md"))
            except OSError as exc:
                log.warning(kv("cleanup.remove_failed", path="SURVEY.md", error=str(exc)))

    # Clean old temp files
    temp_stats = manager.cleanup_temp_directory(max_age_days=7)
    if temp_stats['files_deleted'] > 0:
        log.info(
            kv("cleanup.deleted_temp", files=temp_stats['files_deleted'], max_age_days=7)
        )

    log.info(kv("cleanup.complete"))


if __name__ == "__main__":
    # Run cleanup when called directly
    manager = CleanupManager()
    log.info(manager.get_cleanup_report())

    response = input("\nProceed with cleanup? (y/n): ")
    if response.lower() == 'y':
        cleanup_after_run(keep_survey=True, organize=True)
