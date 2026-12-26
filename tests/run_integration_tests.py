#!/usr/bin/env python3
"""
Скрипт для запуска integration тестов.
"""

import argparse
import sys
from pathlib import Path


def check_environment():
    """Проверяет окружение для integration тестов."""
    warnings = []
    
    # Проверяем наличие тестовых данных
    if not Path('videos').exists() and not Path('EvilEyeData').exists():
        warnings.append("Test data directories (videos/, EvilEyeData/) not found")
    
    # Проверяем наличие конфигураций
    if not Path('evileye/samples_configs').exists():
        warnings.append("Sample configs directory not found")
    
    if warnings:
        print("Warnings:")
        for warning in warnings:
            print(f"  - {warning}")
        print()
    
    return len(warnings) == 0

if __package__:
    from .run_all_tests import run_tests
else:
    from run_all_tests import run_tests

def run_integration_tests(category=None, verbose=False, markers=None):
    check_environment()
    return run_tests('integration', category, verbose, markers=markers)


def main():
    """Главная функция."""
    parser = argparse.ArgumentParser(description='Run integration tests')
    parser.add_argument('--category', 
                       help='Run tests for specific category (capture, detection, etc.)')
    parser.add_argument('-v', '--verbose', action='store_true',
                       help='Verbose output')
    parser.add_argument('-m', '--markers',
                       help='Run tests matching markers (e.g., "slow or database")')
    
    args = parser.parse_args()
    
    exit_code = run_integration_tests(
        category=args.category,
        verbose=args.verbose,
        markers=args.markers
    )
    
    sys.exit(exit_code)

if __name__ == '__main__':
    main()

